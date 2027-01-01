import base64
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Count
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from reportlab.platypus.doctemplate import LayoutError
from redis.exceptions import RedisError
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from .api_views import OdooMenuFeed, OdooMenuRateThrottle
from .middleware import SystemTimezoneMiddleware
from .pos_api_views import POSCheckoutSerializer, POSLineSerializer
from .staff_api_serializers import (
    ImageFileField,
    StaffCategorySerializer,
    StaffProductSerializer,
)
from .models import (
    Category,
    ChatConversation,
    ChatEmailVerification,
    ChatMessage,
    CustomerProfile,
    CustomerReview,
    GuestCart,
    GuestCartItem,
    Lodge,
    LodgeBlockout,
    LodgeReservation,
    LabelBatch,
    LabelIdentifier,
    Order,
    OrderEmailVerification,
    OrderItem,
    Payment,
    PaymentReceipt,
    Product,
    ResortConfiguration,
    ReviewRequest,
    SalesDocument,
    SalesDocumentLine,
    ServiceInquiry,
    StaffProfile,
    StaffPushSubscription,
    StaffReservationRead,
    StaffRolePageGrant,
    SupportTicket,
    SystemSettingsAuditLog,
)
from .email_notifications import (
    _send_email,
    notify_order_created,
    notify_order_updated,
    notify_reservation_status,
    send_staff_password_reset_email,
)
from .payment_receipts import create_payment_receipt
from .push_notifications import notify_new_order, notify_new_reservation
from .review_tokens import lodge_review_token, product_review_token
from purchasing.models import (
    CashFinanceAccount,
    CashFinanceTransaction,
    FinanceEmployee,
    FinanceAccount,
    InventoryLocation,
    InventoryStockBalance,
    InventoryStockMovement,
    JournalEntry,
    JournalLine,
    PurchasingItem,
    PurchasingSettings,
    Recipe,
    RecipeCostHistory,
    RecipeIngredient,
    RecipeVersion,
    StockDeduction,
)


class ImageFileFieldLimitTests(SimpleTestCase):
    def test_accepts_images_up_to_10_mb(self):
        image = SimpleUploadedFile(
            "large-image.jpg",
            b"x" * (10 * 1024 * 1024),
            content_type="image/jpeg",
        )

        validated_image = ImageFileField().run_validation(image)

        self.assertEqual(validated_image.size, 10 * 1024 * 1024)

    def test_rejects_images_over_10_mb(self):
        image = SimpleUploadedFile(
            "oversized-image.jpg",
            b"x" * (10 * 1024 * 1024 + 1),
            content_type="image/jpeg",
        )

        with self.assertRaises(ValidationError):
            ImageFileField().run_validation(image)


class SystemTimezoneMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.request = RequestFactory().get("/health/")
        self.middleware = SystemTimezoneMiddleware(
            lambda request: HttpResponse("ok")
        )

    @patch("core.middleware.cache.get", side_effect=RedisError("cache unavailable"))
    @patch("core.middleware.ResortConfiguration.objects.filter")
    def test_cache_read_failure_uses_default_timezone(
        self,
        filter_config,
        get_cache,
    ):
        response = self.middleware(self.request)

        self.assertEqual(response.status_code, 200)
        get_cache.assert_called_once_with("system_settings.time_zone")
        filter_config.assert_not_called()

    @patch("core.middleware.cache.get", side_effect=ValueError("invalid Redis URL"))
    @patch("core.middleware.ResortConfiguration.objects.filter")
    def test_invalid_cache_configuration_uses_default_timezone(
        self,
        filter_config,
        get_cache,
    ):
        response = self.middleware(self.request)

        self.assertEqual(response.status_code, 200)
        get_cache.assert_called_once_with("system_settings.time_zone")
        filter_config.assert_not_called()

    @patch("core.middleware.cache.set", side_effect=RedisError("cache unavailable"))
    @patch("core.middleware.cache.get", return_value=None)
    @patch("core.middleware.ResortConfiguration.objects.filter")
    def test_cache_write_failure_does_not_fail_request(
        self,
        filter_config,
        get_cache,
        set_cache,
    ):
        filter_config.return_value.values_list.return_value.first.return_value = None

        response = self.middleware(self.request)

        self.assertEqual(response.status_code, 200)
        get_cache.assert_called_once_with("system_settings.time_zone")
        set_cache.assert_called_once()


class POSSerializerInitializationTests(SimpleTestCase):
    @patch("core.pos_api_views.visible_category_ids")
    def test_line_serializer_does_not_query_categories_on_initialization(
        self,
        visible_ids,
    ):
        POSLineSerializer()

        visible_ids.assert_not_called()

    @patch("core.pos_api_views.visible_category_ids", return_value={7})
    def test_checkout_serializer_scopes_products_on_initialization(
        self,
        visible_ids,
    ):
        serializer = POSCheckoutSerializer()
        product_queryset = serializer.fields["items"].child.fields["product"].queryset

        visible_ids.assert_called_once_with()
        self.assertIn("menu_item_categories", str(product_queryset.query))


class OdooMenuRateThrottleTests(SimpleTestCase):
    @patch(
        "core.api_views.AnonRateThrottle.allow_request",
        side_effect=RedisError("cache unavailable"),
    )
    def test_redis_failure_does_not_block_menu_feed(self, allow_request):
        request = RequestFactory().get("/api/v1/odoo/menu/")

        self.assertTrue(
            OdooMenuRateThrottle().allow_request(request, OdooMenuFeed())
        )
        allow_request.assert_called_once()

    @patch("core.api_views.AnonRateThrottle.allow_request", return_value=False)
    def test_menu_feed_retains_throttle_when_cache_is_available(self, allow_request):
        request = RequestFactory().get("/api/v1/odoo/menu/")

        self.assertFalse(
            OdooMenuRateThrottle().allow_request(request, OdooMenuFeed())
        )
        allow_request.assert_called_once()

    def test_menu_feed_uses_cache_resilient_throttle(self):
        self.assertEqual(OdooMenuFeed.throttle_classes, (OdooMenuRateThrottle,))


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    RESEND_API_KEY="",
)
class PublicOrderingApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.category = Category.objects.create(name="Burgers")
        self.product = Product.objects.create(
            name="Resort Burger",
            category=self.category,
            price_ugx=12000,
            is_available=True,
        )

    def test_public_menu_lists_visible_hierarchical_categories_and_multiple_assignments(self):
        child = Category.objects.create(
            name="Grilled burgers",
            parent=self.category,
        )
        grandchild = Category.objects.create(
            name="Spicy burgers",
            parent=child,
        )
        other = Category.objects.create(name="Lunch favourites")
        hidden = Category.objects.create(name="Staff specials", is_visible=False)
        hidden_parent = Category.objects.create(
            name="Private menu",
            is_visible=False,
        )
        hidden_child = Category.objects.create(
            name="Private sides",
            parent=hidden_parent,
        )
        hidden_grandchild = Category.objects.create(
            name="Private sauces",
            parent=hidden_child,
        )
        self.product.categories.add(
            child,
            grandchild,
            other,
            hidden,
            hidden_child,
            hidden_grandchild,
        )

        category_response = self.client.get("/api/v1/categories/")
        product_response = self.client.get("/api/v1/products/")
        child_response = self.client.get(
            "/api/v1/products/",
            {"category": child.slug},
        )
        path_response = self.client.get(
            "/api/v1/products/",
            {"category": f"/{self.category.slug}/{child.slug}"},
        )
        deep_path_response = self.client.get(
            "/api/v1/products/",
            {"category": f"/{self.category.slug}/{child.slug}/{grandchild.slug}"},
        )
        hidden_response = self.client.get(
            "/api/v1/products/",
            {"category": hidden.slug},
        )

        category_rows = category_response.data
        self.assertIn(child.pk, {row["id"] for row in category_rows})
        self.assertIn(grandchild.pk, {row["id"] for row in category_rows})
        self.assertNotIn(hidden.pk, {row["id"] for row in category_rows})
        self.assertNotIn(hidden_child.pk, {row["id"] for row in category_rows})
        self.assertNotIn(hidden_grandchild.pk, {row["id"] for row in category_rows})
        category_order = [row["id"] for row in category_rows]
        self.assertEqual(
            category_order.index(child.pk),
            category_order.index(self.category.pk) + 1,
        )
        self.assertEqual(
            next(row for row in category_rows if row["id"] == child.pk)["path"],
            f"/{self.category.slug}/{child.slug}",
        )
        self.assertEqual(len(product_response.data), 1)
        self.assertEqual(len(child_response.data), 1)
        self.assertEqual(len(path_response.data), 1)
        self.assertEqual(len(deep_path_response.data), 1)
        self.assertEqual(hidden_response.data, [])
        self.assertEqual(
            set(product_response.data[0]["category_ids"]),
            {self.category.pk, child.pk, grandchild.pk, other.pk},
        )

    def test_hidden_menu_products_stay_in_admin_but_not_public_catalog(self):
        self.product.is_menu_visible = False
        self.product.save(update_fields=("is_menu_visible",))

        product_response = self.client.get("/api/v1/products/")
        menu_response = self.client.get("/api/v1/odoo/menu/")
        order_response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "order_type": "dine_in",
                "location": "Table 4",
                "payment_method": "cash",
                "items": [{"product": self.product.slug, "quantity": 1}],
            },
            format="json",
        )

        self.assertEqual(product_response.data, [])
        self.assertNotIn(self.product.pk, {row["id"] for row in menu_response.data["products"]})
        self.assertEqual(order_response.status_code, 400)

    def test_default_product_groups_are_available_after_migration(self):
        for name in ("Menu", "Farm Products", "Bar", "Outside Catering", "Others"):
            self.assertTrue(
                Category.objects.filter(name=name, parent__isnull=True).exists(),
                name,
            )
        self.assertTrue(
            Category.objects.filter(name="Beverages", parent__name="Bar").exists()
        )

    def test_farm_feed_uses_product_visibility_without_exposing_farm_in_menu(self):
        farm_category = Category.objects.get(slug="farm-products")
        farm_category.is_visible = True
        farm_category.save(update_fields=("is_visible",))
        farm_product = Product.objects.create(
            name="Farm Tomatoes",
            category=farm_category,
            price_ugx=3500,
        )
        farm_product.categories.add(farm_category)
        hidden_product = Product.objects.create(
            name="Unpublished Farm Greens",
            category=farm_category,
            price_ugx=2500,
            is_menu_visible=False,
        )
        hidden_product.categories.add(farm_category)

        farm_response = self.client.get("/api/v1/farm/products/")
        product_response = self.client.get("/api/v1/products/")
        menu_response = self.client.get("/api/v1/odoo/menu/")
        menu_order_response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "order_type": "dine_in",
                "location": "Table 4",
                "payment_method": "cash",
                "items": [{"product": farm_product.slug, "quantity": 1}],
            },
            format="json",
        )

        self.assertEqual(farm_response.status_code, 200)
        farm_products = farm_response.data["products"]
        self.assertEqual([row["id"] for row in farm_products], [farm_product.pk])
        self.assertTrue(farm_products[0]["is_available"])
        self.assertEqual(farm_products[0]["price"], 3500)
        self.assertNotIn(
            farm_category.pk,
            {row["id"] for row in menu_response.data["categories"]},
        )
        self.assertNotIn(farm_product.pk, {row["id"] for row in product_response.data})
        self.assertNotIn(
            farm_product.pk,
            {row["id"] for row in menu_response.data["products"]},
        )
        self.assertEqual(menu_order_response.status_code, 400)

    def test_farm_order_uses_catalog_price_and_retries_idempotently(self):
        farm_category = Category.objects.get(slug="farm-products")
        farm_product = Product.objects.create(
            name="Farm Eggs",
            category=farm_category,
            price_ugx=1800,
        )
        farm_product.categories.add(farm_category)
        payload = {
            "guest_name": "Farm Customer",
            "phone": "+256700000000",
            "email": "farm.customer@example.com",
            "order_type": "farm_sale",
            "location": "Farm",
            "payment_method": "cash",
            "submission_id": str(uuid.uuid4()),
            "items": [{"product": farm_product.slug, "quantity": 3}],
        }

        first_response = self.client.post(
            "/api/v1/orders/",
            payload,
            format="json",
        )
        retry_response = self.client.post(
            "/api/v1/orders/",
            payload,
            format="json",
        )

        self.assertEqual(first_response.status_code, 201, first_response.data)
        self.assertEqual(retry_response.status_code, 200, retry_response.data)
        self.assertEqual(first_response.data["number"], retry_response.data["number"])
        order = Order.objects.get(number=first_response.data["number"])
        self.assertEqual(order.order_type, Order.OrderType.FARM_SALE)
        self.assertEqual(order.total_ugx, 5400)
        self.assertEqual(Order.objects.filter(order_type=Order.OrderType.FARM_SALE).count(), 1)

    def test_farm_orders_reject_hidden_or_nonfarm_products(self):
        farm_category = Category.objects.get(slug="farm-products")
        hidden_farm_product = Product.objects.create(
            name="Hidden Farm Produce",
            category=farm_category,
            price_ugx=1000,
            is_menu_visible=False,
        )
        hidden_farm_product.categories.add(farm_category)
        payload = {
            "guest_name": "Farm Customer",
            "phone": "+256700000000",
            "email": "farm.customer@example.com",
            "order_type": "farm_sale",
            "location": "Farm",
            "submission_id": str(uuid.uuid4()),
            "items": [{"product": hidden_farm_product.slug, "quantity": 1}],
        }

        hidden_response = self.client.post(
            "/api/v1/orders/",
            payload,
            format="json",
        )
        payload["submission_id"] = str(uuid.uuid4())
        payload["items"] = [{"product": self.product.slug, "quantity": 1}]
        nonfarm_response = self.client.post(
            "/api/v1/orders/",
            payload,
            format="json",
        )

        self.assertEqual(hidden_response.status_code, 400)
        self.assertEqual(nonfarm_response.status_code, 400)
        self.assertFalse(Order.objects.filter(order_type=Order.OrderType.FARM_SALE).exists())

    def test_odoo_menu_feed_includes_hierarchy_and_live_stock_availability(self):
        child = Category.objects.create(
            name="Grilled burgers",
            parent=self.category,
        )
        grandchild = Category.objects.create(
            name="Spicy burgers",
            parent=child,
        )
        self.product.categories.add(child, grandchild)
        self.product.track_stock = True
        self.product.save(update_fields=("track_stock",))
        main_location, _ = InventoryLocation.objects.get_or_create(
            code="MAIN",
            defaults={"name": "Main store"},
        )
        item = PurchasingItem.objects.create(
            name="Burger stock",
            linked_menu_product=self.product,
            quantity_on_hand=4,
        )
        balance = InventoryStockBalance.objects.create(
            item=item,
            location=main_location,
            quantity_on_hand=4,
        )

        response = self.client.get("/api/v1/odoo/menu/")

        self.assertEqual(response.status_code, 200)
        category_ids = [row["id"] for row in response.data["categories"]]
        self.assertEqual(len(category_ids), len(set(category_ids)))
        category = next(
            row for row in response.data["categories"] if row["id"] == child.pk
        )
        self.assertEqual(category["parent_id"], self.category.pk)
        grandchild_row = next(
            row for row in response.data["categories"] if row["id"] == grandchild.pk
        )
        self.assertEqual(grandchild_row["parent_id"], child.pk)
        self.assertEqual(
            grandchild_row["path"],
            f"/{self.category.slug}/{child.slug}/{grandchild.slug}",
        )
        product = next(
            row for row in response.data["products"] if row["id"] == self.product.pk
        )
        self.assertTrue(product["is_available"])
        self.assertEqual(product["stock_status"], "in_stock")
        self.assertEqual(
            product["category_ids"],
            [self.category.pk, child.pk, grandchild.pk],
        )
        self.assertNotIn("categories", product)

        balance.quantity_on_hand = 0
        balance.save(update_fields=("quantity_on_hand",))
        response = self.client.get("/api/v1/odoo/menu/")
        product = next(
            row for row in response.data["products"] if row["id"] == self.product.pk
        )
        self.assertFalse(product["is_available"])
        self.assertEqual(product["stock_status"], "out_of_stock")

    def test_odoo_menu_feed_calculates_recipe_availability_from_current_stock(self):
        self.product.recipe_enabled = True
        self.product.save(update_fields=("recipe_enabled",))
        main_location, _ = InventoryLocation.objects.get_or_create(
            code="MAIN",
            defaults={"name": "Main store"},
        )
        item = PurchasingItem.objects.create(
            name="Recipe ingredient",
            unit_of_measure="each",
            quantity_on_hand=0,
        )
        balance = InventoryStockBalance.objects.create(
            item=item,
            location=main_location,
            quantity_on_hand=0,
        )
        recipe = Recipe.objects.create(
            product=self.product,
            auto_unavailable_when_insufficient=True,
        )
        RecipeIngredient.objects.create(
            recipe=recipe,
            item=item,
            quantity=1,
            unit_of_measure="each",
        )

        response = self.client.get("/api/v1/odoo/menu/")
        product = next(
            row for row in response.data["products"] if row["id"] == self.product.pk
        )
        self.assertFalse(product["is_available"])
        self.assertEqual(product["stock_status"], "out_of_stock")

        balance.quantity_on_hand = 1
        balance.save(update_fields=("quantity_on_hand",))
        response = self.client.get("/api/v1/odoo/menu/")
        product = next(
            row for row in response.data["products"] if row["id"] == self.product.pk
        )
        self.assertTrue(product["is_available"])
        self.assertEqual(product["stock_status"], "in_stock")

    def test_backend_reservation_page_renders_with_lodge_preselection_support(self):
        response = self.client.get(
            "/reservation/",
            {"lodge": "lake-cottage"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Request a cottage stay")
        self.assertContains(response, 'id="reservation-form"')
        self.assertContains(response, "new URLSearchParams(window.location.search)")

    def test_order_uses_catalog_price_and_creates_unpaid_order(self):
        response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "order_type": "dine_in",
                "location": "Table 4",
                "payment_method": "cash",
                "items": [{"product": self.product.slug, "quantity": 2}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        order = Order.objects.get(number=response.data["number"])
        self.assertEqual(order.total_ugx, 24000)
        self.assertEqual(order.payment_status, Order.PaymentStatus.UNPAID)
        self.assertEqual(order.items.get().line_total_ugx, 24000)

    @patch("core.api_views.notify_new_order")
    def test_new_order_schedules_staff_push_after_commit(self, push_order):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/v1/orders/",
                {
                    "guest_name": "A Guest",
                    "phone": "+256700000000",
                    "order_type": "dine_in",
                    "location": "Table 4",
                    "items": [{"product": self.product.slug, "quantity": 1}],
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201)
        push_order.assert_called_once()
        self.assertEqual(push_order.call_args.args[0].number, response.data["number"])

    def test_order_creation_succeeds_when_notification_callbacks_fail(self):
        with (
            self.captureOnCommitCallbacks(execute=True),
            patch(
                "core.api_views.notify_new_order",
                side_effect=ValueError("Invalid test push key"),
            ),
            patch(
                "core.api_views.notify_order_created",
                side_effect=RuntimeError("Email provider unavailable"),
            ),
        ):
            response = self.client.post(
                "/api/v1/orders/",
                {
                    "guest_name": "A Guest",
                    "phone": "+256700000000",
                    "order_type": "dine_in",
                    "location": "Table 4",
                    "items": [{"product": self.product.slug, "quantity": 1}],
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201)
        self.assertTrue(Order.objects.filter(number=response.data["number"]).exists())

    @override_settings(
        VAPID_PUBLIC_KEY="public-key",
        VAPID_PRIVATE_KEY="private-key",
        VAPID_SUBJECT="mailto:admin@kalitusi.com",
    )
    @patch("core.push_notifications.webpush")
    def test_new_order_push_targets_all_active_staff_subscriptions(self, send_push):
        staff_model = get_user_model()
        active_staff = staff_model.objects.create_user(
            username="active-push-staff", password="staff-password", is_staff=True
        )
        active_staff.groups.add(Group.objects.get(name="Admin"))
        inactive_staff = staff_model.objects.create_user(
            username="inactive-push-staff",
            password="staff-password",
            is_staff=True,
            is_active=False,
        )
        for user, endpoint in (
            (active_staff, "https://fcm.googleapis.com/fcm/send/active"),
            (inactive_staff, "https://fcm.googleapis.com/fcm/send/inactive"),
        ):
            StaffPushSubscription.objects.create(
                user=user,
                endpoint=endpoint,
                p256dh="p256dh-key",
                auth="auth-key",
            )
        order = Order.objects.create(
            guest_name="Guest",
            phone="+256700000000",
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
        )

        with self.captureOnCommitCallbacks(execute=True):
            notify_new_order(order)

        send_push.assert_called_once()
        self.assertEqual(
            send_push.call_args.kwargs["subscription_info"]["endpoint"],
            "https://fcm.googleapis.com/fcm/send/active",
        )

    def test_guest_cart_uses_backend_token_and_catalog_prices(self):
        create_response = self.client.post("/api/v1/cart/create/", {}, format="json")
        token = create_response.data["token"]
        stored_cart = GuestCart.objects.get()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        add_response = self.client.post(
            "/api/v1/cart/items/",
            {"product": self.product.slug, "quantity": 2},
            format="json",
        )
        cart_response = self.client.get("/api/v1/cart/")

        self.assertEqual(create_response.status_code, 201)
        self.assertNotEqual(stored_cart.token_digest, token)
        self.assertEqual(add_response.status_code, 200)
        self.assertEqual(cart_response.data["item_count"], 2)
        self.assertEqual(cart_response.data["subtotal_ugx"], 24000)
        self.assertEqual(cart_response.data["items"][0]["price"], 12000)

    def test_guest_cart_imports_existing_browser_items_on_creation(self):
        response = self.client.post(
            "/api/v1/cart/create/",
            {"items": [{"product": self.product.slug, "quantity": 3}]},
            format="json",
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {response.data['token']}"
        )

        cart_response = self.client.get("/api/v1/cart/")

        self.assertEqual(response.status_code, 201)
        self.assertEqual(cart_response.data["item_count"], 3)
        self.assertEqual(cart_response.data["subtotal_ugx"], 36000)

    def test_guest_cart_rejects_missing_token(self):
        response = self.client.get("/api/v1/cart/")

        self.assertEqual(response.status_code, 401)

    def test_guest_cart_updates_and_removes_items(self):
        create_response = self.client.post("/api/v1/cart/create/", {}, format="json")
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {create_response.data['token']}"
        )
        self.client.post(
            "/api/v1/cart/items/",
            {"product": self.product.slug, "quantity": 2},
            format="json",
        )

        update_response = self.client.patch(
            f"/api/v1/cart/items/{self.product.slug}/",
            {"quantity": 4},
            format="json",
        )
        self.assertEqual(update_response.data["item_count"], 4)

        remove_response = self.client.delete(
            f"/api/v1/cart/items/{self.product.slug}/"
        )
        self.assertEqual(remove_response.status_code, 200)
        self.assertEqual(remove_response.data["item_count"], 0)

    def test_guest_cart_order_uses_server_items_and_clears_the_cart(self):
        create_response = self.client.post("/api/v1/cart/create/", {}, format="json")
        token = create_response.data["token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.client.post(
            "/api/v1/cart/items/",
            {"product": self.product.slug, "quantity": 2},
            format="json",
        )

        order_response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "order_type": "dine_in",
                "location": "Table 4",
                "payment_method": "cash",
                "cart_token": token,
            },
            format="json",
        )

        self.assertEqual(order_response.status_code, 201)
        order = Order.objects.get(number=order_response.data["number"])
        self.assertEqual(order.total_ugx, 24000)
        self.assertEqual(order.items.get().quantity, 2)
        self.assertEqual(self.client.get("/api/v1/cart/").data["item_count"], 0)

    def test_customer_can_track_order_with_number_and_email_without_private_fields(self):
        order_response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "email": "guest@example.com",
                "order_type": "dine_in",
                "location": "Table 4",
                "items": [{"product": self.product.slug, "quantity": 2}],
            },
            format="json",
        )

        response = self.client.post(
            "/api/v1/orders/track/",
            {
                "number": order_response.data["number"].lower(),
                "email": "GUEST@example.com",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], Order.Status.NEW)
        self.assertEqual(response.data["status_label"], "New")
        self.assertEqual(response.data["items"][0]["product_name"], self.product.name)
        self.assertNotIn("email", response.data)
        self.assertNotIn("phone", response.data)
        self.assertNotIn("guest_name", response.data)

    def test_customer_order_tracking_requires_matching_email(self):
        order_response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "email": "guest@example.com",
                "order_type": "dine_in",
                "location": "Table 4",
                "items": [{"product": self.product.slug, "quantity": 1}],
            },
            format="json",
        )

        response = self.client.post(
            "/api/v1/orders/track/",
            {"number": order_response.data["number"], "email": "another@example.com"},
            format="json",
        )

        self.assertEqual(response.status_code, 404)

    @patch("core.api_views.send_order_history_verification_code", return_value=True)
    def test_customer_can_view_only_recent_orders_after_single_use_email_code(
        self, send_code
    ):
        recent_order = Order.objects.create(
            guest_name="Recent Guest",
            phone="+256700000020",
            email="guest@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
        )
        expired_order = Order.objects.create(
            guest_name="Expired Guest",
            phone="+256700000021",
            email="guest@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 2",
        )
        other_customer_order = Order.objects.create(
            guest_name="Other Guest",
            phone="+256700000022",
            email="other@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 3",
        )
        Order.objects.filter(pk=expired_order.pk).update(
            created_at=timezone.now() - timedelta(days=2, minutes=1)
        )

        request_response = self.client.post(
            "/api/v1/orders/history/request-code/",
            {"email": "GUEST@example.com"},
            format="json",
        )
        code = send_code.call_args.args[1]
        verify_response = self.client.post(
            "/api/v1/orders/history/verify-code/",
            {"email": "guest@example.com", "code": code},
            format="json",
        )
        replay_response = self.client.post(
            "/api/v1/orders/history/verify-code/",
            {"email": "guest@example.com", "code": code},
            format="json",
        )

        self.assertEqual(request_response.status_code, 200)
        self.assertEqual(
            [order["number"] for order in verify_response.data["orders"]],
            [recent_order.number],
        )
        self.assertNotIn("email", verify_response.data["orders"][0])
        self.assertNotIn("guest_name", verify_response.data["orders"][0])
        self.assertNotIn("phone", verify_response.data["orders"][0])
        self.assertEqual(replay_response.status_code, 400)
        self.assertTrue(Order.objects.filter(pk=other_customer_order.pk).exists())
        self.assertEqual(
            OrderEmailVerification.objects.filter(consumed_at__isnull=False).count(),
            1,
        )

    @patch("core.api_views.send_order_history_verification_code", return_value=True)
    def test_order_history_code_is_not_sent_without_recent_orders(self, send_code):
        response = self.client.post(
            "/api/v1/orders/history/request-code/",
            {"email": "no-orders@example.com"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        send_code.assert_not_called()
        self.assertEqual(OrderEmailVerification.objects.count(), 0)

    @patch("core.chat_api_views.send_chat_verification_code", return_value=True)
    @patch("core.chat_api_views.send_chat_admin_notification", return_value=True)
    def test_guest_can_verify_email_and_exchange_messages_with_staff(
        self, send_admin_notification, send_code
    ):
        code_response = self.client.post(
            "/api/v1/chats/request-code/",
            {"name": "Chat Guest", "email": "CHAT@example.com"},
            format="json",
        )
        code = send_code.call_args.args[1]
        verify_response = self.client.post(
            "/api/v1/chats/verify-code/",
            {"email": "chat@example.com", "code": code},
            format="json",
        )

        self.assertEqual(code_response.status_code, 200)
        self.assertEqual(verify_response.status_code, 200)
        self.assertEqual(verify_response.data["conversation"]["guest_name"], "Chat Guest")
        self.assertEqual(len(verify_response.data["messages"]), 0)
        self.assertEqual(
            ChatEmailVerification.objects.filter(consumed_at__isnull=False).count(),
            1,
        )

        anonymous_message = self.client.post(
            "/api/v1/chats/messages/",
            {"body": "Hello"},
            format="json",
        )
        self.assertEqual(anonymous_message.status_code, 401)

        self.client.credentials(
            HTTP_AUTHORIZATION=f"Chat {verify_response.data['token']}"
        )
        customer_message = self.client.post(
            "/api/v1/chats/messages/",
            {"body": "Can you help me with a booking?"},
            format="json",
        )
        history_response = self.client.get("/api/v1/chats/messages/")

        self.assertEqual(customer_message.status_code, 201)
        self.assertEqual(customer_message.data["sender"], ChatMessage.Sender.CUSTOMER)
        self.assertEqual(history_response.status_code, 200)
        self.assertEqual(len(history_response.data["messages"]), 1)
        send_admin_notification.assert_called_once()

    @patch("core.chat_api_views.send_chat_verification_code", return_value=True)
    def test_chat_email_code_is_single_use_and_limited_to_five_attempts(self, send_code):
        self.client.post(
            "/api/v1/chats/request-code/",
            {"name": "Chat Guest", "email": "chat-code@example.com"},
            format="json",
        )
        correct_code = send_code.call_args.args[1]
        for _ in range(5):
            response = self.client.post(
                "/api/v1/chats/verify-code/",
                {
                    "email": "chat-code@example.com",
                    "code": "000000" if correct_code != "000000" else "000001",
                },
                format="json",
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            self.client.post(
                "/api/v1/chats/verify-code/",
                {"email": "chat-code@example.com", "code": correct_code},
                format="json",
            ).status_code,
            400,
        )
        self.assertFalse(ChatConversation.objects.exists())

    @patch("core.api_views.send_order_history_verification_code", return_value=True)
    def test_archived_order_is_not_available_for_customer_tracking_or_history(
        self, send_code
    ):
        order = Order.objects.create(
            guest_name="Archived Guest",
            phone="+256700000023",
            email="archived@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
            archived_at=timezone.now(),
        )

        tracking_response = self.client.post(
            "/api/v1/orders/track/",
            {"number": order.number, "email": order.email},
            format="json",
        )
        code_response = self.client.post(
            "/api/v1/orders/history/request-code/",
            {"email": order.email},
            format="json",
        )

        self.assertEqual(tracking_response.status_code, 404)
        self.assertEqual(code_response.status_code, 200)
        send_code.assert_not_called()

    def test_customer_tracking_expires_after_two_days_but_order_remains_for_staff(self):
        order_response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "email": "guest@example.com",
                "order_type": "dine_in",
                "location": "Table 4",
                "items": [{"product": self.product.slug, "quantity": 1}],
            },
            format="json",
        )
        order = Order.objects.get(number=order_response.data["number"])
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=2, minutes=1)
        )

        tracking_response = self.client.post(
            "/api/v1/orders/track/",
            {"number": order.number, "email": "guest@example.com"},
            format="json",
        )

        self.assertEqual(tracking_response.status_code, 410)
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    def test_customer_tracking_reflects_staff_order_and_payment_updates(self):
        order_response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "email": "guest@example.com",
                "order_type": "dine_in",
                "location": "Table 4",
                "items": [{"product": self.product.slug, "quantity": 1}],
            },
            format="json",
        )
        staff_user = get_user_model().objects.create_user(
            username="order-staff", password="staff-password", is_staff=True
        )
        staff_user.groups.add(Group.objects.get(name="Admin"))
        token = Token.objects.create(user=staff_user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        status_response = self.client.patch(
            f"/api/v1/staff/orders/{Order.objects.get(number=order_response.data['number']).id}/",
            {"status": Order.Status.ACCEPTED},
            format="json",
        )
        order = Order.objects.get(number=order_response.data["number"])
        payment_response = self.client.post(
            "/api/v1/staff/payments/",
            {
                "order_id": order.id,
                "amount_ugx": order.total_ugx,
                "method": Payment.Method.CASH,
                "transaction_reference": "TEST-TRACK-PAYMENT-1",
            },
            format="json",
        )
        tracking_response = self.client.post(
            "/api/v1/orders/track/",
            {"number": order_response.data["number"], "email": "guest@example.com"},
            format="json",
        )

        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(payment_response.status_code, 201)
        self.assertEqual(tracking_response.status_code, 200)
        self.assertEqual(tracking_response.data["status"], Order.Status.ACCEPTED)
        self.assertEqual(tracking_response.data["status_label"], "Confirmed")
        self.assertEqual(
            tracking_response.data["payment_status"], Order.PaymentStatus.PAID
        )
        self.assertEqual(tracking_response.data["amount_paid_ugx"], order.total_ugx)

    def test_staff_cannot_skip_order_statuses_or_change_payment_status_directly(self):
        staff_user = get_user_model().objects.create_user(
            username="restricted-order-staff",
            password="staff-password",
            is_staff=True,
        )
        staff_user.groups.add(Group.objects.get(name="Admin"))
        token = Token.objects.create(user=staff_user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        order = Order.objects.create(
            guest_name="Order Guest",
            phone="+256700000000",
            order_type=Order.OrderType.DINE_IN,
            location="Table 2",
        )

        skip_response = self.client.patch(
            f"/api/v1/staff/orders/{order.id}/",
            {"status": Order.Status.COMPLETED},
            format="json",
        )
        paid_response = self.client.patch(
            f"/api/v1/staff/orders/{order.id}/",
            {"status": Order.Status.ACCEPTED},
            format="json",
        )
        paid_order_response = self.client.patch(
            f"/api/v1/staff/orders/{order.id}/",
            {"payment_status": Order.PaymentStatus.PAID},
            format="json",
        )
        revert_response = self.client.patch(
            f"/api/v1/staff/orders/{order.id}/",
            {"payment_status": Order.PaymentStatus.UNPAID},
            format="json",
        )

        self.assertEqual(skip_response.status_code, 400)
        self.assertEqual(paid_response.status_code, 200)
        self.assertEqual(paid_order_response.status_code, 400)
        self.assertEqual(revert_response.status_code, 400)

        cancelled_order = Order.objects.create(
            guest_name="Cancelled Guest",
            phone="+256700000003",
            order_type=Order.OrderType.DINE_IN,
            location="Table 3",
            status=Order.Status.CANCELLED,
        )
        cancelled_payment_response = self.client.patch(
            f"/api/v1/staff/orders/{cancelled_order.id}/",
            {"payment_status": Order.PaymentStatus.PAID},
            format="json",
        )
        self.assertEqual(cancelled_payment_response.status_code, 400)

    def test_public_order_is_visible_to_staff_orders_api(self):
        order_response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "order_type": "dine_in",
                "location": "Table 4",
                "items": [{"product": self.product.slug, "quantity": 1}],
            },
            format="json",
        )
        self.assertEqual(order_response.status_code, 201)

        staff_user = get_user_model().objects.create_user(
            username="staff", password="staff-password", is_staff=True
        )
        staff_user.groups.add(Group.objects.get(name="Admin"))
        token = Token.objects.create(user=staff_user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        staff_response = self.client.get("/api/v1/staff/orders/")

        self.assertEqual(staff_response.status_code, 200)
        self.assertEqual(staff_response.data[0]["number"], order_response.data["number"])
        self.assertEqual(staff_response.data[0]["email"], "")
        self.assertEqual(
            staff_response.data[0]["items"][0]["product_image_url"],
            self.product.image_url,
        )
        tracking_response = self.client.post(
            "/api/v1/orders/track/",
            {
                "number": order_response.data["number"],
                "email": "guest@example.com",
            },
            format="json",
        )
        self.assertEqual(tracking_response.status_code, 404)

    def test_unavailable_product_cannot_be_ordered(self):
        self.product.is_available = False
        self.product.save()
        response = self.client.post(
            "/api/v1/orders/",
            {
                "guest_name": "A Guest",
                "phone": "+256700000000",
                "order_type": "dine_in",
                "location": "Table 4",
                "items": [{"product": self.product.slug, "quantity": 1}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_reservation_is_pending_and_validates_lodge_capacity(self):
        lodge = Lodge.objects.create(name="Lake Cottage", capacity=3)
        check_in = date.today() + timedelta(days=10)
        check_out = check_in + timedelta(days=2)
        response = self.client.post(
            "/api/v1/reservations/",
            {
                "lodge": lodge.slug,
                "guest_name": "A Guest",
                "email": "guest@example.com",
                "phone": "+256700000000",
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "children": 1,
                "status": LodgeReservation.Status.CONFIRMED,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        reservation = LodgeReservation.objects.get(reference=response.data["reference"])
        self.assertEqual(reservation.status, LodgeReservation.Status.PENDING)

        response = self.client.post(
            "/api/v1/reservations/",
            {
                "lodge": lodge.slug,
                "guest_name": "Another Guest",
                "email": "another@example.com",
                "phone": "+256700000001",
                "check_in": check_in.isoformat(),
                "check_out": (check_in + timedelta(days=1)).isoformat(),
                "adults": 4,
                "children": 0,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    @patch("core.api_views.notify_staff_new_reservation")
    def test_pending_reservation_schedules_staff_push_after_commit(self, push_reservation):
        lodge = Lodge.objects.create(name="Push Cottage")
        check_in = date.today() + timedelta(days=12)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/v1/reservations/",
                {
                    "lodge": lodge.slug,
                    "guest_name": "A Guest",
                    "email": "guest@example.com",
                    "phone": "+256700000000",
                    "check_in": check_in.isoformat(),
                    "check_out": (check_in + timedelta(days=2)).isoformat(),
                    "adults": 2,
                    "children": 0,
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201)
        push_reservation.assert_called_once()
        self.assertEqual(
            push_reservation.call_args.args[0].reference,
            response.data["reference"],
        )

    def test_pending_reservations_do_not_block_but_booked_stays_and_blockouts_do(self):
        lodge = Lodge.objects.create(name="Cedar Cottage", capacity=4)
        today = date.today()
        LodgeReservation.objects.create(
            lodge=lodge,
            guest_name="Pending Guest",
            phone="+256700000001",
            check_in=today + timedelta(days=4),
            check_out=today + timedelta(days=7),
            status=LodgeReservation.Status.PENDING,
        )
        LodgeReservation.objects.create(
            lodge=lodge,
            guest_name="In-house Guest",
            phone="+256700000003",
            check_in=today - timedelta(days=1),
            check_out=today + timedelta(days=4),
            status=LodgeReservation.Status.CHECKED_IN,
        )
        LodgeBlockout.objects.create(
            lodge=lodge,
            start_date=today + timedelta(days=8),
            end_date=today + timedelta(days=10),
            reason="Maintenance",
        )

        overlapping = self.client.get(
            "/api/v1/lodges/",
            {
                "check_in": (today + timedelta(days=6)).isoformat(),
                "check_out": (today + timedelta(days=8)).isoformat(),
                "guests": 2,
            },
        )
        blocked = self.client.get(
            "/api/v1/lodges/",
            {
                "check_in": (today + timedelta(days=9)).isoformat(),
                "check_out": (today + timedelta(days=11)).isoformat(),
            },
        )
        checked_in_overlap = self.client.get(
            "/api/v1/lodges/",
            {
                "check_in": (today + timedelta(days=2)).isoformat(),
                "check_out": (today + timedelta(days=3)).isoformat(),
                "guests": 2,
            },
        )
        duplicate = self.client.post(
            "/api/v1/reservations/",
            {
                "lodge": lodge.slug,
                "guest_name": "Second Guest",
                "email": "second@example.com",
                "phone": "+256700000002",
                "check_in": (today + timedelta(days=6)).isoformat(),
                "check_out": (today + timedelta(days=8)).isoformat(),
                "adults": 2,
                "children": 0,
            },
            format="json",
        )
        confirmed_overlap = self.client.post(
            "/api/v1/reservations/",
            {
                "lodge": lodge.slug,
                "guest_name": "Guest During Confirmed Stay",
                "email": "confirmed-overlap@example.com",
                "phone": "+256700000004",
                "check_in": (today + timedelta(days=2)).isoformat(),
                "check_out": (today + timedelta(days=3)).isoformat(),
                "adults": 1,
                "children": 0,
            },
            format="json",
        )
        self.assertEqual(overlapping.status_code, 200)
        self.assertEqual(blocked.status_code, 200)
        self.assertEqual(checked_in_overlap.status_code, 200)
        self.assertEqual([item["slug"] for item in overlapping.data], [lodge.slug])
        self.assertEqual(blocked.data, [])
        self.assertEqual(checked_in_overlap.data, [])
        self.assertEqual(duplicate.status_code, 201)
        self.assertEqual(confirmed_overlap.status_code, 400)
        self.assertIn("lodge", confirmed_overlap.data)

    def test_lodge_calendar_distinguishes_bookings_from_unavailable_dates(self):
        lodge = Lodge.objects.create(name="Calendar Cottage", capacity=4)
        month_start = (date.today().replace(day=1) + timedelta(days=32)).replace(day=1)
        booked_check_in = month_start + timedelta(days=10)
        LodgeReservation.objects.create(
            lodge=lodge,
            guest_name="Booked Guest",
            phone="+256700000001",
            check_in=booked_check_in,
            check_out=booked_check_in + timedelta(days=2),
            status=LodgeReservation.Status.CONFIRMED,
        )
        pending_check_in = month_start + timedelta(days=20)
        LodgeReservation.objects.create(
            lodge=lodge,
            guest_name="Pending Guest",
            phone="+256700000002",
            check_in=pending_check_in,
            check_out=pending_check_in + timedelta(days=2),
            status=LodgeReservation.Status.PENDING,
        )
        blocked_start = month_start + timedelta(days=15)
        LodgeBlockout.objects.create(
            lodge=lodge,
            start_date=blocked_start,
            end_date=blocked_start + timedelta(days=2),
            reason="Maintenance",
        )

        response = self.client.get(
            f"/api/v1/lodges/{lodge.slug}/availability/",
            {
                "month": month_start.strftime("%Y-%m"),
                "nights": 2,
                "guests": 2,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(booked_check_in.isoformat(), response.data["unavailable_dates"])
        self.assertIn((booked_check_in - timedelta(days=1)).isoformat(), response.data["unavailable_dates"])
        self.assertIn((blocked_start - timedelta(days=1)).isoformat(), response.data["unavailable_dates"])
        self.assertIn((booked_check_in + timedelta(days=2)).isoformat(), response.data["available_dates"])
        self.assertIn(booked_check_in.isoformat(), response.data["booked_dates"])
        self.assertIn((booked_check_in - timedelta(days=1)).isoformat(), response.data["booked_dates"])
        self.assertNotIn((blocked_start - timedelta(days=1)).isoformat(), response.data["booked_dates"])
        self.assertIn(pending_check_in.isoformat(), response.data["available_dates"])

    def test_lodge_calendar_returns_available_checkout_dates_for_selected_checkin(self):
        lodge = Lodge.objects.create(name="Checkout Calendar Cottage", capacity=4)
        month_start = (date.today().replace(day=1) + timedelta(days=32)).replace(day=1)
        booked_check_in = month_start + timedelta(days=10)
        LodgeReservation.objects.create(
            lodge=lodge,
            guest_name="Confirmed Guest",
            phone="+256700000001",
            check_in=booked_check_in,
            check_out=booked_check_in + timedelta(days=2),
            status=LodgeReservation.Status.CONFIRMED,
        )
        selected_check_in = booked_check_in - timedelta(days=1)

        response = self.client.get(
            f"/api/v1/lodges/{lodge.slug}/availability/",
            {
                "month": month_start.strftime("%Y-%m"),
                "nights": 1,
                "guests": 2,
                "check_in": selected_check_in.isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("available_check_out_dates", response.data)
        self.assertEqual(response.data["check_in"], selected_check_in.isoformat())
        self.assertIn(booked_check_in.isoformat(), response.data["available_check_out_dates"])
        self.assertIn(
            (booked_check_in + timedelta(days=1)).isoformat(),
            response.data["booked_check_out_dates"],
        )
        self.assertNotIn(booked_check_in.isoformat(), response.data["booked_check_out_dates"])

    def test_calendar_does_not_label_past_dates_as_booked(self):
        lodge = Lodge.objects.create(name="Past Date Calendar Cottage")
        today = timezone.localdate()

        response = self.client.get(
            f"/api/v1/lodges/{lodge.slug}/availability/",
            {"month": today.strftime("%Y-%m"), "nights": 1, "guests": 1},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(today.isoformat(), response.data["available_dates"])
        self.assertTrue(
            any(day < today.isoformat() for day in response.data["unavailable_dates"])
        )
        self.assertEqual(response.data["booked_dates"], [])

    def test_public_reservation_enforces_lodge_stay_rules(self):
        lodge = Lodge.objects.create(name="Minimum Stay Lodge", min_nights=2)
        response = self.client.post(
            "/api/v1/reservations/",
            {
                "lodge": lodge.slug,
                "guest_name": "A Guest",
                "email": "guest@example.com",
                "phone": "+256700000000",
                "check_in": (date.today() + timedelta(days=5)).isoformat(),
                "check_out": (date.today() + timedelta(days=6)).isoformat(),
                "adults": 1,
                "children": 0,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("check_out", response.data)

    def test_reservation_submission_emails_guest_and_staff_when_configured(self):
        lodge = Lodge.objects.create(name="Email Cottage")
        check_in = date.today() + timedelta(days=9)
        with (
            override_settings(
                EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                EMAIL_HOST="smtp.example.com",
                DEFAULT_FROM_EMAIL="reservations@example.com",
                RESEND_API_KEY="",
                STAFF_NOTIFICATION_EMAIL="",
                RESERVATION_NOTIFICATION_EMAIL="frontdesk@example.com",
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                "/api/v1/reservations/",
                {
                    "lodge": lodge.slug,
                    "guest_name": "Email Guest",
                    "email": "guest@example.com",
                    "phone": "+256700000000",
                    "check_in": check_in.isoformat(),
                    "check_out": (check_in + timedelta(days=2)).isoformat(),
                    "adults": 1,
                    "children": 0,
                },
                format="json",
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, ["guest@example.com"])
        self.assertEqual(mail.outbox[1].to, ["frontdesk@example.com"])


@override_settings(
    ADMIN_PORTAL_URL="https://admin.kalitusi.com",
    DEFAULT_FROM_EMAIL="notifications@kalitusi.com",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_HOST="smtp.resend.com",
    EMAIL_HOST_PASSWORD="test-resend-key",
    EMAIL_HOST_USER="resend",
    EMAIL_PORT=587,
    EMAIL_USE_TLS=True,
    RESEND_API_KEY="",
    STAFF_NOTIFICATION_EMAIL="admin@example.com",
)
@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    RESEND_API_KEY="",
    EMAIL_HOST="smtp.test",
    DEFAULT_FROM_EMAIL="noreply@kalitusi.com",
)
class PaymentReceiptApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user(
            username="payment-staff",
            password="staff-password",
            email="staff@example.com",
            is_staff=True,
        )
        self.staff.groups.add(Group.objects.get(name="Admin"))
        self.token = Token.objects.create(user=self.staff)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        self.category = Category.objects.create(name="Receipt test category")
        self.product = Product.objects.create(
            name="Receipt test item",
            category=self.category,
            price_ugx=10000,
        )
        self.order = Order.objects.create(
            guest_name="Receipt Guest",
            phone="+256700000001",
            email="receipt.guest@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 7",
            total_ugx=20000,
        )
        OrderItem.objects.create(
            order=self.order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=10000,
            quantity=2,
            line_total_ugx=20000,
        )
        self.reservation = LodgeReservation.objects.create(
            lodge=Lodge.objects.create(name="Receipt Cottage", capacity=4),
            guest_name="Stay Guest",
            email="stay.guest@example.com",
            phone="+256700000002",
            check_in=date.today() + timedelta(days=30),
            check_out=date.today() + timedelta(days=32),
            adults=2,
            children=1,
        )
        finance_settings = PurchasingSettings.objects.get(pk=1)
        self.cash_finance_account = CashFinanceAccount.objects.create(
            name="Payment receipt cash",
            kind=CashFinanceAccount.AccountKind.CASH,
            finance_account=finance_settings.cash_account,
            opening_balance_ugx=Decimal("1000.00"),
        )
        self.mobile_finance_account = CashFinanceAccount.objects.create(
            name="Payment receipt mobile",
            kind=CashFinanceAccount.AccountKind.MOBILE_MONEY,
            finance_account=finance_settings.bank_account,
        )
        self.bank_finance_account = CashFinanceAccount.objects.create(
            name="Payment receipt bank",
            kind=CashFinanceAccount.AccountKind.BANK,
            finance_account=finance_settings.bank_account,
        )

    def _record_payment(self, **overrides):
        data = {
            "order_id": self.order.id,
            "amount_ugx": 5000,
            "method": Payment.Method.CASH,
            "transaction_reference": "POS-RECEIPT-1",
        }
        data.update(overrides)
        for field in ("order_id", "reservation_id"):
            if data.get(field) is None:
                data.pop(field, None)
        return self.client.post("/api/v1/staff/payments/", data, format="json")

    def test_partial_and_final_verified_payments_create_separate_pdf_receipts(self):
        partial = self._record_payment()
        self.assertEqual(partial.status_code, 201)
        self.assertTrue(partial.data["email_sent"])
        self.assertIsNone(partial.data["review_email_sent"])
        self.assertEqual(partial.data["balance_ugx"], 15000)
        self.assertEqual(partial.data["payment_status"], Order.PaymentStatus.PARTIAL)
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.PARTIAL)

        receipt = PaymentReceipt.objects.get(number=partial.data["receipt_number"])
        self.assertTrue(bytes(receipt.pdf_data).startswith(b"%PDF"))
        self.assertIn(b"RECEIPT", bytes(receipt.pdf_data))
        self.assertIn(b"DESCRIPTION", bytes(receipt.pdf_data))
        self.assertIn(b"TOTAL BAL:", bytes(receipt.pdf_data))
        self.assertIn(b"POS-RECEIPT-1", bytes(receipt.pdf_data))
        self.assertEqual(receipt.total_due_ugx, 20000)
        self.assertEqual(receipt.paid_to_date_ugx, 5000)
        self.assertEqual(receipt.balance_ugx, 15000)
        attachment = mail.outbox[0].attachments[0]
        self.assertEqual(attachment[0], f"{receipt.number}.pdf")
        self.assertEqual(attachment[2], "application/pdf")
        self.assertTrue(attachment[1].startswith(b"%PDF"))
        self.assertEqual(attachment[1], bytes(receipt.pdf_data))

        final = self._record_payment(
            amount_ugx=15000,
            transaction_reference="POS-RECEIPT-2",
        )
        self.assertEqual(final.status_code, 201)
        self.assertEqual(final.data["balance_ugx"], 0)
        self.assertEqual(final.data["payment_status"], Order.PaymentStatus.PAID)
        self.assertIsNone(final.data["review_email_sent"])
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(PaymentReceipt.objects.filter(payment__order=self.order).count(), 2)
        self.assertEqual(
            self.cash_finance_account.balance_ugx(),
            Decimal("21000.00"),
        )
        self.assertEqual(
            CashFinanceTransaction.objects.filter(
                idempotency_key__startswith="sale-payment:"
            ).count(),
            2,
        )

    def test_verified_payment_routes_to_matching_mobile_money_account(self):
        response = self._record_payment(
            amount_ugx=2000,
            method=Payment.Method.MOBILE_MONEY,
            transaction_reference="MOBILE-RECEIPT-1",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.mobile_finance_account.balance_ugx(), Decimal("2000.00"))
        payment = Payment.objects.get(transaction_reference="MOBILE-RECEIPT-1")
        self.assertEqual(
            CashFinanceTransaction.objects.get(
                idempotency_key=f"sale-payment:{payment.pk}"
            ).account_id,
            self.mobile_finance_account.pk,
        )

    def test_card_payment_routes_to_the_bank_account(self):
        response = self._record_payment(
            amount_ugx=3000,
            method=Payment.Method.CARD_AT_COUNTER,
            transaction_reference="CARD-RECEIPT-1",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.bank_finance_account.balance_ugx(), Decimal("3000.00"))

    def test_final_order_payment_sends_separate_clickable_review_email(self):
        self.order.status = Order.Status.COMPLETED
        self.order.save(update_fields=["status"])

        response = self._record_payment(
            amount_ugx=20000,
            transaction_reference="POS-COMPLETED-ORDER",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(response.data["review_email_sent"])
        self.assertNotIn("/customer-review?token=", mail.outbox[0].body)
        invitation = mail.outbox[1]
        self.assertIn("Rate your Kalitusi order", invitation.subject)
        self.assertIn("No account sign-in is required", invitation.body)
        invitation_html = invitation.alternatives[0].content
        self.assertIn("Rate 5 out of 5 stars", invitation_html)
        self.assertIn("&amp;rating=5", invitation_html)

    def test_reservation_payment_does_not_send_review_invitation(self):
        self.reservation.status = LodgeReservation.Status.COMPLETED
        self.reservation.total_due_ugx = 25000
        self.reservation.save(update_fields=["status", "total_due_ugx"])

        response = self._record_payment(
            order_id=None,
            reservation_id=self.reservation.id,
            amount_ugx=25000,
            transaction_reference="POS-COMPLETED-STAY",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIsNone(response.data["review_email_sent"])
        self.assertNotIn("Rate your Kalitusi stay", mail.outbox[0].subject)

    def test_duplicate_transaction_reference_is_rejected_without_second_receipt(self):
        first = self._record_payment()
        duplicate = self._record_payment(
            order_id=None,
            reservation_id=self.reservation.id,
        )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("transaction_reference", duplicate.data)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(PaymentReceipt.objects.count(), 1)
        self.assertEqual(
            CashFinanceTransaction.objects.filter(
                idempotency_key__startswith="sale-payment:"
            ).count(),
            1,
        )

    def test_overpayment_and_unpriced_reservation_cannot_create_receipts(self):
        order_overpayment = self._record_payment(amount_ugx=20001)
        reservation_without_total = self._record_payment(
            order_id=None,
            reservation_id=self.reservation.id,
        )

        self.assertEqual(order_overpayment.status_code, 400)
        self.assertEqual(reservation_without_total.status_code, 400)
        self.assertEqual(Payment.objects.count(), 0)
        self.assertEqual(PaymentReceipt.objects.count(), 0)

    def test_staff_payment_submission_cannot_claim_an_unverified_state(self):
        response = self._record_payment(status="pending")

        self.assertEqual(response.status_code, 400)
        self.assertIn("status", response.data)
        self.assertEqual(Payment.objects.count(), 0)
        self.assertEqual(PaymentReceipt.objects.count(), 0)

    def test_reservation_total_partial_payment_and_customer_lookup(self):
        response = self.client.patch(
            f"/api/v1/staff/reservations/{self.reservation.id}/",
            {"total_due_ugx": 600000},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

        payment = self._record_payment(
            order_id=None,
            reservation_id=self.reservation.id,
            amount_ugx=250000,
            method=Payment.Method.MOBILE_MONEY,
            transaction_reference="MM-RESERVATION-1",
        )
        self.assertEqual(payment.status_code, 201)
        self.assertEqual(payment.data["balance_ugx"], 350000)

        tracking = self.client.post(
            "/api/v1/reservations/track/",
            {
                "reference": self.reservation.reference,
                "email": self.reservation.email,
            },
            format="json",
        )
        self.assertEqual(tracking.status_code, 200)
        self.assertEqual(tracking.data["total_due_ugx"], 600000)
        self.assertEqual(tracking.data["amount_paid_ugx"], 250000)
        self.assertEqual(tracking.data["balance_ugx"], 350000)
        self.assertEqual(len(tracking.data["receipts"]), 1)
        self.assertEqual(tracking.data["receipts"][0]["receipt_number"], payment.data["receipt_number"])

        denied = self.client.post(
            "/api/v1/reservations/track/",
            {
                "reference": self.reservation.reference,
                "email": "wrong@example.com",
            },
            format="json",
        )
        self.assertEqual(denied.status_code, 404)

    def test_receipt_download_requires_matching_booking_and_email(self):
        payment = self._record_payment()
        receipt_number = payment.data["receipt_number"]
        Order.objects.filter(pk=self.order.pk).update(
            created_at=timezone.now() - timedelta(days=3)
        )
        lookup = self.client.post(
            "/api/v1/orders/receipts/",
            {"number": self.order.number, "email": self.order.email},
            format="json",
        )
        self.assertEqual(lookup.status_code, 200)
        self.assertEqual(len(lookup.data["receipts"]), 1)
        self.assertNotIn("transaction_reference", lookup.data["receipts"][0])

        denied = self.client.post(
            "/api/v1/orders/receipts/download/",
            {
                "number": self.order.number,
                "email": "wrong@example.com",
                "receipt_number": receipt_number,
            },
            format="json",
        )
        self.assertEqual(denied.status_code, 404)

        downloaded = self.client.post(
            "/api/v1/orders/receipts/download/",
            {
                "number": self.order.number,
                "email": self.order.email,
                "receipt_number": receipt_number,
            },
            format="json",
        )
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded["Content-Type"], "application/pdf")
        self.assertTrue(downloaded.content.startswith(b"%PDF"))
        self.assertIn("private, no-store", downloaded["Cache-Control"])

    def test_public_verification_response_does_not_expose_customer_or_transaction_data(self):
        with patch(
            "core.payment_receipts.secrets.token_urlsafe",
            return_value="receipt-verification-test-token",
        ):
            payment = self._record_payment()

        response = self.client.get(
            "/api/v1/receipts/verify/receipt-verification-test-token/"
        )

        self.assertEqual(payment.status_code, 201)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["receipt_number"], payment.data["receipt_number"])
        self.assertEqual(response.data["status"], "verified")
        self.assertNotIn("customer_name", response.data)
        self.assertNotIn("email", response.data)
        self.assertNotIn("transaction_reference", response.data)

        browser_response = self.client.get(
            "/api/v1/receipts/verify/receipt-verification-test-token/",
            HTTP_ACCEPT=(
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            ),
        )

        self.assertEqual(browser_response.status_code, 200)
        self.assertTrue(browser_response["Content-Type"].startswith("text/html"))
        self.assertEqual(browser_response.data["status"], "verified")
        page = browser_response.content.decode("utf-8")
        self.assertIn("Payment receipt verified", page)
        self.assertIn("UGX 5,000", page)
        self.assertIn("Receipt number", page)
        self.assertNotIn("receipt.guest@example.com", page)
        self.assertEqual(browser_response["X-Robots-Tag"], "noindex, nofollow")

        not_found = self.client.get(
            "/api/v1/receipts/verify/unknown-receipt-token/",
            HTTP_ACCEPT=(
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            ),
        )
        self.assertEqual(not_found.status_code, 404)
        self.assertIn("Receipt not found", not_found.content.decode("utf-8"))

    def test_unverified_payment_cannot_generate_a_receipt(self):
        payment = Payment.objects.create(
            order=self.order,
            amount_ugx=1000,
            method=Payment.Method.CASH,
            transaction_reference="UNVERIFIED-1",
            status="pending",
        )
        with self.assertRaises(ValueError):
            create_payment_receipt(payment)
        self.assertFalse(PaymentReceipt.objects.filter(payment=payment).exists())

    def test_receipt_email_can_be_resent_and_is_attached(self):
        payment = self._record_payment()
        mail.outbox.clear()

        response = self.client.post(
            f"/api/v1/staff/payment-receipts/{payment.data['id']}/resend/",
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.order.email])
        self.assertEqual(mail.outbox[0].attachments[0][2], "application/pdf")

    @override_settings(RESEND_API_KEY="re_test_key")
    def test_resend_api_receipt_attachment_is_base64_encoded(self):
        response_context = MagicMock()
        response_context.status = 200
        urlopen_context = MagicMock()
        urlopen_context.__enter__.return_value = response_context

        with patch(
            "core.email_notifications.urlopen",
            return_value=urlopen_context,
        ) as resend_request:
            response = self._record_payment()

        payload = json.loads(resend_request.call_args.args[0].data.decode("utf-8"))
        attachment = payload["attachments"][0]
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["email_sent"])
        self.assertEqual(attachment["filename"], f"{response.data['receipt_number']}.pdf")
        self.assertNotIn("content_type", attachment)
        self.assertTrue(
            base64.b64decode(attachment["content"]).startswith(b"%PDF")
        )

    def test_receipt_search_and_payment_status_filter(self):
        partial = self._record_payment()
        self._record_payment(
            amount_ugx=15000,
            transaction_reference="POS-RECEIPT-2",
        )

        partial_list = self.client.get(
            "/api/v1/staff/payment-receipts/",
            {"status": "partial", "q": partial.data["receipt_number"]},
        )
        paid_list = self.client.get(
            "/api/v1/staff/payment-receipts/",
            {"status": "paid"},
        )

        self.assertEqual(partial_list.status_code, 200)
        self.assertEqual(partial_list.data["count"], 1)
        self.assertEqual(partial_list.data["results"][0]["receipt_number"], partial.data["receipt_number"])
        self.assertEqual(paid_list.status_code, 200)
        self.assertEqual(paid_list.data["count"], 1)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    RESEND_API_KEY="",
    EMAIL_HOST="smtp.test",
    DEFAULT_FROM_EMAIL="notifications@kalitusi.com",
    STAFF_NOTIFICATION_EMAIL="admin@example.com",
)
class TransactionalEmailAndPasswordResetTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user(
            username="email-staff",
            password="initial-password",
            email="admin@example.com",
            is_staff=True,
        )
        self.staff.groups.add(Group.objects.get(name="Admin"))
        self.staff_token = Token.objects.create(user=self.staff)
        self.category = Category.objects.create(name="Email test category")
        self.product = Product.objects.create(
            name="Email test item",
            category=self.category,
            price_ugx=12000,
        )

    def test_order_creation_emails_customer_thank_you_and_staff_alert(self):
        self.product.image_url = (
            "https://res.cloudinary.com/kalitusi/image/upload/sample-product.jpg"
        )
        self.product.save(update_fields=["image_url"])
        with (
            self.captureOnCommitCallbacks(execute=True),
            patch("core.api_views.notify_new_order"),
        ):
            response = self.client.post(
                "/api/v1/orders/",
                {
                    "guest_name": "Order Guest",
                    "phone": "+256700000000",
                    "email": "guest@example.com",
                    "order_type": "dine_in",
                    "location": "Table 2",
                    "items": [{"product": self.product.slug, "quantity": 2}],
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, ["guest@example.com"])
        self.assertIn("Thank you", mail.outbox[0].subject)
        self.assertIn("Thank You for Your Order!", mail.outbox[0].body)
        self.assertIn("Hello Order Guest,", mail.outbox[0].body)
        self.assertIn("Order Number | " + response.data["number"], mail.outbox[0].body)
        self.assertIn("Order Status | New", mail.outbox[0].body)
        self.assertIn("Payment Status | Unpaid", mail.outbox[0].body)
        self.assertIn("Order Type | Dine-in", mail.outbox[0].body)
        self.assertIn("Table | Table 2", mail.outbox[0].body)
        self.assertIn("Item | Quantity | Unit Price | Subtotal", mail.outbox[0].body)
        self.assertIn("Total Amount: UGX 24,000", mail.outbox[0].body)
        self.assertIn("Experience Nature. Experience Kalitusi.", mail.outbox[0].body)
        self.assertIn(response.data["number"], mail.outbox[0].body)
        order_html = mail.outbox[0].alternatives[0].content
        self.assertIn("Kalitusi%20Nature%20Resort", order_html)
        self.assertIn(self.product.image_url, order_html)
        self.assertIn("<table", order_html)
        self.assertEqual(mail.outbox[1].to, ["admin@example.com"])
        self.assertIn("New order", mail.outbox[1].subject)

    def test_order_status_email_and_verified_payment_receipt_email(self):
        order = Order.objects.create(
            guest_name="Order Guest",
            phone="+256700000000",
            email="guest@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 2",
            total_ugx=12000,
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {self.staff_token.key}"
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/v1/staff/orders/{order.pk}/",
                {"status": Order.Status.ACCEPTED},
                format="json",
            )
        payment_response = self.client.post(
            "/api/v1/staff/payments/",
            {
                "order_id": order.id,
                "amount_ugx": order.total_ugx,
                "method": Payment.Method.CASH,
                "transaction_reference": "POS-EMAIL-RECEIPT-1",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(payment_response.status_code, 201)
        self.assertTrue(payment_response.data["email_sent"])
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(mail.outbox[0].to, ["guest@example.com"])
        self.assertIn("Your Order Has Been Confirmed!", mail.outbox[0].body)
        self.assertIn("begin preparing it shortly", mail.outbox[0].body)
        self.assertIn("What's Next?", mail.outbox[0].body)
        self.assertIn("Confirmed", mail.outbox[0].body)
        self.assertEqual(mail.outbox[2].to, ["guest@example.com"])
        self.assertIn(payment_response.data["receipt_number"], mail.outbox[2].body)
        self.assertEqual(mail.outbox[2].attachments[0][0], f"{payment_response.data['receipt_number']}.pdf")
        self.assertEqual(mail.outbox[2].attachments[0][2], "application/pdf")
        self.assertTrue(mail.outbox[2].attachments[0][1].startswith(b"%PDF"))
        self.assertEqual(mail.outbox[1].to, ["admin@example.com"])

    def test_order_status_transitions_have_distinct_customer_messages(self):
        order = Order.objects.create(
            guest_name="Order Guest",
            phone="+256700000000",
            email="guest@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 56",
        )
        transitions = (
            (
                Order.Status.ACCEPTED,
                "Your Order Has Been Confirmed!",
                "Confirmed",
            ),
            (
                Order.Status.PREPARING,
                "Your Order Is Being Prepared!",
                "Preparing",
            ),
            (Order.Status.READY, "Your Order Is Ready!", "Ready"),
            (
                Order.Status.COMPLETED,
                "Your Order Has Been Completed!",
                "Completed",
            ),
        )
        previous_status = Order.Status.NEW

        for status_value, heading, status_label in transitions:
            with self.subTest(status=status_value):
                order.status = status_value
                notify_order_updated(
                    order,
                    previous_status,
                    Order.PaymentStatus.UNPAID,
                )
                customer_email = mail.outbox[0]
                self.assertIn(heading, customer_email.subject)
                self.assertIn(heading, customer_email.body)
                self.assertIn(f"Order Status | {status_label}", customer_email.body)
                self.assertIn("What's Next?", customer_email.body)
                previous_status = status_value
                mail.outbox.clear()

    def test_order_cancellation_email_includes_reason_and_refund_apology(self):
        order = Order.objects.create(
            guest_name="Order Guest",
            phone="+256700000000",
            email="guest@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 56",
            status=Order.Status.CANCELLED,
            cancellation_reason="Kitchen <maintenance> & closure.",
        )

        notify_order_updated(
            order,
            Order.Status.NEW,
            Order.PaymentStatus.UNPAID,
        )

        customer_email = mail.outbox[0]
        self.assertEqual(customer_email.to, ["guest@example.com"])
        self.assertIn("Dear Order Guest,", customer_email.body)
        self.assertIn(
            "Reason for cancellation: Kitchen <maintenance> & closure.",
            customer_email.body,
        )
        self.assertIn(
            "unable to fulfill your order as planned.",
            customer_email.body,
        )
        self.assertIn("arrange a full refund", customer_email.body)
        self.assertIn("Customer Service Team", customer_email.body)
        cancellation_html = customer_email.alternatives[0].content
        self.assertIn(
            "Reason for cancellation: Kitchen &lt;maintenance&gt; &amp; closure.",
            cancellation_html,
        )

    def test_reservation_creation_and_confirmation_email_customer_and_staff(self):
        lodge = Lodge.objects.create(
            name="Email Cottage",
            image_url="https://res.cloudinary.com/kalitusi/image/upload/email-cottage.jpg",
        )
        check_in = date.today() + timedelta(days=30)
        with (
            self.captureOnCommitCallbacks(execute=True),
            patch("core.api_views.notify_staff_new_reservation"),
        ):
            response = self.client.post(
                "/api/v1/reservations/",
                {
                    "lodge": lodge.slug,
                    "guest_name": "Reservation Guest",
                    "email": "guest@example.com",
                    "phone": "+256700000000",
                    "check_in": check_in.isoformat(),
                    "check_out": (check_in + timedelta(days=2)).isoformat(),
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Your Reservation Request Has Been Received!", mail.outbox[0].subject)
        self.assertIn("pending confirmation", mail.outbox[0].body)
        self.assertIn("Reservation Number |", mail.outbox[0].body)
        reservation_html = mail.outbox[0].alternatives[0].content
        self.assertIn(lodge.image_url, reservation_html)
        self.assertIn("<table", reservation_html)
        self.assertIn("Reservation Status", reservation_html)
        self.assertEqual(mail.outbox[1].to, ["admin@example.com"])

        mail.outbox.clear()
        reservation = LodgeReservation.objects.get(
            reference=response.data["reference"]
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {self.staff_token.key}"
        )
        with self.captureOnCommitCallbacks(execute=True):
            confirmed = self.client.patch(
                f"/api/v1/staff/reservations/{reservation.pk}/",
                {
                    "status": LodgeReservation.Status.CONFIRMED,
                    "nightly_rate_ugx": 120000,
                },
                format="json",
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(len(mail.outbox), 2)
        confirmation_email = mail.outbox[0]
        self.assertIn("Your Reservation Invoice", confirmation_email.subject)
        self.assertIn("Reservation Guest", confirmation_email.body)
        self.assertIn("Total Invoice Amount: UGX 240,000", confirmation_email.body)
        self.assertIn("Account Number | 6010343540", confirmation_email.body)
        self.assertNotIn("max-width:600px", confirmation_email.alternatives[0].content)
        self.assertEqual(len(confirmation_email.attachments), 1)
        invoice_filename, invoice_pdf, content_type = confirmation_email.attachments[0]
        self.assertTrue(invoice_filename.startswith("Kalitusi-Invoice-COT-"))
        self.assertEqual(content_type, "application/pdf")
        self.assertTrue(invoice_pdf.startswith(b"%PDF"))
        self.assertIn(b"6010343540", invoice_pdf)
        self.assertEqual(
            SalesDocument.objects.get(reservation=reservation).total_ugx,
            240000,
        )
        invoice_line = SalesDocument.objects.get(reservation=reservation).items.get()
        self.assertEqual(invoice_line.quantity, 2)
        self.assertEqual(invoice_line.unit_cost_ugx, 120000)
        self.assertEqual(invoice_line.line_total_ugx, 240000)
        self.assertEqual(mail.outbox[1].to, ["admin@example.com"])

    def test_reservation_status_emails_have_distinct_customer_copy(self):
        lodge = Lodge.objects.create(name="Email Cottage")
        check_in = date.today() + timedelta(days=30)
        reservation = LodgeReservation.objects.create(
            lodge=lodge,
            guest_name="Reservation Guest",
            email="guest@example.com",
            phone="+256700000000",
            check_in=check_in,
            check_out=check_in + timedelta(days=2),
        )
        transitions = (
            (
                LodgeReservation.Status.DECLINED,
                "Reservation Request Update",
                "Rejected",
            ),
            (
                LodgeReservation.Status.CANCELLED,
                "Your Reservation Has Been Cancelled",
                "Cancelled",
            ),
            (
                LodgeReservation.Status.CHECKED_IN,
                "Welcome to Kalitusi!",
                "Checked In",
            ),
            (
                LodgeReservation.Status.COMPLETED,
                "Thank You for Staying with Us!",
                "Checked Out",
            ),
        )

        for status_value, heading, status_label in transitions:
            with self.subTest(status=status_value):
                reservation.status = status_value
                if status_value == LodgeReservation.Status.CANCELLED:
                    reservation.cancellation_reason = (
                        "Unexpected closure & maintenance."
                    )
                    reservation.save(
                        update_fields=["status", "cancellation_reason"]
                    )
                else:
                    reservation.save(update_fields=["status"])
                notify_reservation_status(reservation)

                customer_email = mail.outbox[0]
                self.assertIn(heading, customer_email.subject)
                self.assertIn(heading, customer_email.body)
                self.assertIn(
                    f"Reservation Status | {status_label}",
                    customer_email.body,
                )
                self.assertIn("<table", customer_email.alternatives[0].content)
                if status_value == LodgeReservation.Status.CANCELLED:
                    self.assertIn(
                        "Dear Reservation Guest,",
                        customer_email.body,
                    )
                    self.assertIn(
                        "We sincerely apologize to inform you that, due to "
                        "unforeseen operational circumstances",
                        customer_email.body,
                    )
                    self.assertIn(
                        "Reason for cancellation: Unexpected closure & "
                        "maintenance.",
                        customer_email.body,
                    )
                    self.assertIn(
                        "arrange a full refund through the appropriate payment "
                        "method.",
                        customer_email.body,
                    )
                    self.assertIn(
                        "Reason for cancellation: Unexpected closure &amp; "
                        "maintenance.",
                        customer_email.alternatives[0].content,
                    )
                    self.assertIn(
                        "Reservations Team",
                        customer_email.body,
                    )
                mail.outbox.clear()

    def test_staff_account_creation_alerts_operations_without_sending_password(self):
        owner = get_user_model().objects.create_superuser(
            username="email-owner",
            email="owner@example.com",
            password="OwnerPassphrase!934",
        )
        owner_token = Token.objects.create(user=owner)
        owner_client = APIClient()
        owner_client.credentials(HTTP_AUTHORIZATION=f"Token {owner_token.key}")

        with self.captureOnCommitCallbacks(execute=True):
            response = owner_client.post(
                "/api/v1/staff/accounts/",
                {
                    "username": "email-new-staff",
                    "email": "new-staff@example.com",
                    "first_name": "New",
                    "last_name": "Staff",
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["admin@example.com"])
        self.assertIn("New staff account", mail.outbox[0].subject)
        self.assertNotIn(response.data["temporary_password"], mail.outbox[0].body)

    def test_staff_password_reset_is_generic_single_use_and_updates_credentials(self):
        account_profile = StaffProfile.objects.create(
            user=self.staff,
            must_change_password=True,
        )
        missing = self.client.post(
            "/api/v1/auth/password-reset/",
            {"email": "unknown@example.com"},
            format="json",
        )
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

        requested = self.client.post(
            "/api/v1/auth/password-reset/",
            {"email": self.staff.email},
            format="json",
        )
        self.assertEqual(requested.status_code, 200)
        self.assertEqual(requested.data, missing.data)
        self.assertEqual(len(mail.outbox), 1)
        reset_url = next(
            line
            for line in mail.outbox[0].body.splitlines()
            if line.startswith("https://admin.kalitusi.com/")
        )
        self.assertIn("Reset Your Password", mail.outbox[0].body)
        self.assertIn("For security reasons", mail.outbox[0].body)
        reset_html = mail.outbox[0].alternatives[0].content
        self.assertIn("Reset Your Password", reset_html)
        self.assertIn("Reset My Password</a>", reset_html)
        self.assertIn(reset_url.replace("&", "&amp;"), reset_html)
        query = parse_qs(urlsplit(reset_url).query)
        payload = {
            "uid": query["uid"][0],
            "token": query["token"][0],
            "new_password": "NewSecureStaffPassphrase!527",
        }

        with self.captureOnCommitCallbacks(execute=True):
            confirmed = self.client.post(
                "/api/v1/auth/password-reset/confirm/",
                payload,
                format="json",
            )
        self.assertEqual(confirmed.status_code, 200)
        self.staff.refresh_from_db()
        account_profile.refresh_from_db()
        self.assertTrue(self.staff.check_password(payload["new_password"]))
        self.assertFalse(account_profile.must_change_password)
        self.assertFalse(Token.objects.filter(user=self.staff).exists())
        self.assertEqual(len(mail.outbox), 2)

        replayed = self.client.post(
            "/api/v1/auth/password-reset/confirm/",
            payload,
            format="json",
        )
        self.assertEqual(replayed.status_code, 400)

    @override_settings(EMAIL_HOST="", DEFAULT_FROM_EMAIL="")
    def test_staff_password_reset_logs_which_email_settings_are_empty(self):
        with self.assertLogs("core.email_notifications", level="WARNING") as logs:
            response = self.client.post(
                "/api/v1/auth/password-reset/",
                {"email": self.staff.email},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("EMAIL_HOST, DEFAULT_FROM_EMAIL", logs.output[0])
        self.assertNotIn(self.staff.email, logs.output[0])
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(RESEND_API_KEY="test-resend-key")
    def test_staff_password_reset_uses_resend_https_api(self):
        response = MagicMock()
        response.status = 200
        response.__enter__.return_value = response
        response.read.return_value = b""
        with patch("core.email_notifications.urlopen", return_value=response) as urlopen:
            send_staff_password_reset_email(self.staff)

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.resend.com/emails")
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer test-resend-key",
        )
        self.assertEqual(request.get_header("User-agent"), "kalitusi-backend/1.0")
        payload = json.loads(request.data)
        self.assertEqual(payload["to"], [self.staff.email])
        self.assertEqual(payload["from"], "notifications@kalitusi.com")
        self.assertIn("Reset My Password</a>", payload["html"])
        self.assertIn("For security reasons", payload["html"])
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(RESEND_API_KEY="test-resend-key")
    def test_resend_rejection_logs_provider_reason(self):
        error_body = json.dumps(
            {
                "name": "validation_error",
                "message": "The kalitusi.com domain is not verified.",
            }
        ).encode("utf-8")
        error = HTTPError(
            "https://api.resend.com/emails",
            403,
            "Forbidden",
            {},
            BytesIO(error_body),
        )

        with (
            self.assertLogs("core.email_notifications", level="ERROR") as logs,
            patch("core.email_notifications.urlopen", side_effect=error),
        ):
            send_staff_password_reset_email(self.staff)

        self.assertIn("HTTP 403", logs.output[0])
        self.assertIn("validation_error", logs.output[0])
        self.assertIn("domain is not verified", logs.output[0])

    @override_settings(RESEND_API_KEY="test-resend-key")
    def test_resend_rejection_logs_redacted_plain_text_response(self):
        error = HTTPError(
            "https://api.resend.com/emails",
            403,
            "Forbidden",
            {},
            BytesIO(b"Forbidden for user@example.com"),
        )

        with (
            self.assertLogs("core.email_notifications", level="ERROR") as logs,
            patch("core.email_notifications.urlopen", side_effect=error),
        ):
            send_staff_password_reset_email(self.staff)

        self.assertIn("Forbidden for [email redacted]", logs.output[0])
        self.assertNotIn("user@example.com", logs.output[0])

    @override_settings(RESEND_API_KEY="test-resend-key")
    def test_order_confirmation_includes_images_and_tables_in_resend_html(self):
        self.product.image_url = (
            "https://res.cloudinary.com/kalitusi/image/upload/order-item.jpg"
        )
        self.product.save(update_fields=["image_url"])
        order = Order.objects.create(
            guest_name="Order Guest",
            phone="+256700000000",
            email="guest@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 2",
            total_ugx=24000,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=self.product.price_ugx,
            quantity=2,
            line_total_ugx=24000,
        )
        response = MagicMock()
        response.status = 200
        response.__enter__.return_value = response
        response.read.return_value = b""

        with patch("core.email_notifications.urlopen", return_value=response) as urlopen:
            notify_order_created(order)

        request = urlopen.call_args_list[0].args[0]
        payload = json.loads(request.data)
        self.assertIn(self.product.image_url, payload["html"])
        self.assertIn("Kalitusi%20Nature%20Resort", payload["html"])
        self.assertIn("<table", payload["html"])
        self.assertEqual(urlopen.call_count, 2)


class StaffReservationApprovalTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(
            username="staff", password="test-password", is_staff=True
        )
        self.lodge = Lodge.objects.create(name="Garden Lodge", capacity=4)
        today = date.today()
        self.first = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="First Guest",
            phone="+256700000000",
            check_in=today + timedelta(days=4),
            check_out=today + timedelta(days=7),
        )
        self.second = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Second Guest",
            phone="+256700000001",
            check_in=today + timedelta(days=6),
            check_out=today + timedelta(days=8),
        )

    def test_staff_cannot_confirm_overlapping_reservation(self):
        self.first.status = LodgeReservation.Status.CONFIRMED
        self.first.save()
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("staff_reservation_status", args=[self.second.pk]),
            {"status": LodgeReservation.Status.CONFIRMED},
        )
        self.second.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.second.status, LodgeReservation.Status.PENDING)

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        RESEND_API_KEY="",
    )
    def test_legacy_staff_status_change_sends_lifecycle_email(self):
        self.second.delete()
        self.first.email = "guest@example.com"
        self.first.save(update_fields=["email"])
        self.client.force_login(self.staff)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("staff_reservation_status", args=[self.first.pk]),
                {"status": LodgeReservation.Status.CHECKED_IN},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Welcome to Kalitusi!", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, ["guest@example.com"])


class TransactionalDataManagementApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_superuser(
            username="data-owner",
            password="owner-password",
        )
        self.owner_client = APIClient()
        self.owner_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.owner).key}"
        )
        self.admin = user_model.objects.create_user(
            username="data-admin",
            password="admin-password",
            is_staff=True,
        )
        self.admin.groups.add(Group.objects.get(name="Admin"))
        self.admin_client = APIClient()
        self.admin_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}"
        )

        self.category = Category.objects.create(name="Data purge products")
        self.product = Product.objects.create(
            name="Data purge product",
            category=self.category,
            price_ugx=1000,
        )
        self.lodge = Lodge.objects.create(name="Data purge lodge")
        self.order = Order.objects.create(
            guest_name="Purge guest",
            phone="+256700000000",
            order_type=Order.OrderType.DINE_IN,
            location="Counter",
        )
        OrderItem.objects.create(
            order=self.order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=1000,
            quantity=1,
            line_total_ugx=1000,
        )
        self.reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Purge guest",
            phone="+256700000000",
            check_in=date.today(),
            check_out=date.today() + timedelta(days=1),
            total_due_ugx=1000,
        )
        order_payment = Payment.objects.create(
            order=self.order,
            amount_ugx=1000,
            method=Payment.Method.CASH,
            transaction_reference="DATA-PURGE-ORDER-PAYMENT",
            verified_by=self.admin,
        )
        reservation_payment = Payment.objects.create(
            reservation=self.reservation,
            amount_ugx=1000,
            method=Payment.Method.CASH,
            transaction_reference="DATA-PURGE-RESERVATION-PAYMENT",
            verified_by=self.admin,
        )
        for payment, number, digest in (
            (order_payment, "DATA-PURGE-ORDER-RECEIPT", "d" * 64),
            (reservation_payment, "DATA-PURGE-STAY-RECEIPT", "e" * 64),
        ):
            PaymentReceipt.objects.create(
                payment=payment,
                number=number,
                verification_token_digest=digest,
                total_due_ugx=1000,
                paid_to_date_ugx=1000,
                balance_ugx=0,
                pdf_data=b"test-pdf",
            )
        CustomerReview.objects.create(
            product=self.product,
            order=self.order,
            reviewer_name="Purge guest",
            rating=5,
            comment="Order review to clear",
        )
        CustomerReview.objects.create(
            lodge=self.lodge,
            reservation=self.reservation,
            reviewer_name="Purge guest",
            rating=5,
            comment="Reservation review to clear",
        )
        self.sales_document = SalesDocument.objects.create(
            category=SalesDocument.Category.MENU,
            document_date=date.today(),
            payment_method=Payment.Method.CASH,
            total_ugx=1000,
            external_order=self.order,
        )
        self.stock_deduction = StockDeduction.objects.create(
            order=self.order,
            status_at_deduction=Order.Status.COMPLETED,
        )
        item = PurchasingItem.objects.create(
            name="Data purge stock item",
            sku="DATA-PURGE-STOCK",
            category="Test",
        )
        location = InventoryLocation.objects.create(
            name="Data purge inventory location",
            code="DATA-PURGE",
        )
        self.movement = InventoryStockMovement.objects.create(
            item=item,
            location=location,
            movement_type=InventoryStockMovement.MovementType.SALES,
            quantity_out=1,
            previous_balance=1,
            new_balance=0,
            source_type="order",
            source_id=str(self.order.pk),
            created_by=self.admin,
        )
        self.journal_entry = JournalEntry.objects.create(
            source_type=JournalEntry.SourceType.MANUAL_TRANSACTION,
            source_id=self.order.pk,
            memo="Ledger entry remains after data purge",
            created_by=self.admin,
        )

    def test_only_superusers_can_preview_or_clear_transactional_data(self):
        endpoint = "/api/v1/staff/data-management/"
        admin_role = Group.objects.get(name="Admin")
        role_access_response = self.owner_client.put(
            f"/api/v1/staff/account-roles/{admin_role.pk}/page-access/",
            {"pages": ["data"]},
            format="json",
        )
        self.assertEqual(role_access_response.status_code, 400)
        StaffRolePageGrant.objects.create(group=admin_role, page_id="data")

        denied_get = self.admin_client.get(endpoint)
        denied_post = self.admin_client.post(
            endpoint,
            {"confirmation": "DELETE ALL TRANSACTION DATA"},
            format="json",
        )
        self.assertEqual(denied_get.status_code, 403)
        self.assertEqual(denied_post.status_code, 403)
        self.assertNotIn("data", self.admin_client.get("/api/v1/staff/page-access/").data["pages"])
        self.assertEqual(Order.objects.count(), 1)

        summary = self.owner_client.get(endpoint)
        self.assertEqual(summary.status_code, 200, summary.data)
        self.assertEqual(summary.data["orders"], 1)
        self.assertEqual(summary.data["reservations"], 1)
        self.assertEqual(summary.data["payments"], 2)
        self.assertEqual(summary.data["payment_receipts"], 2)
        self.assertEqual(summary.data["customer_reviews"], 2)
        self.assertEqual(summary.data["linked_sales_documents"], 1)

        invalid = self.owner_client.post(
            endpoint,
            {"confirmation": "delete"},
            format="json",
        )
        self.assertEqual(invalid.status_code, 400, invalid.data)
        self.assertTrue(Order.objects.filter(pk=self.order.pk).exists())
        self.assertTrue(LodgeReservation.objects.filter(pk=self.reservation.pk).exists())

        response = self.owner_client.post(
            endpoint,
            {"confirmation": "DELETE ALL TRANSACTION DATA"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["deleted"]["orders"], 1)
        self.assertEqual(response.data["deleted"]["reservations"], 1)
        self.assertEqual(response.data["deleted"]["payments"], 2)
        self.assertEqual(response.data["deleted"]["payment_receipts"], 2)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(LodgeReservation.objects.exists())
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(PaymentReceipt.objects.exists())
        self.assertFalse(CustomerReview.objects.exists())
        self.assertFalse(StockDeduction.objects.exists())
        self.sales_document.refresh_from_db()
        self.assertIsNone(self.sales_document.external_order_id)
        self.assertTrue(InventoryStockMovement.objects.filter(pk=self.movement.pk).exists())
        self.assertTrue(JournalEntry.objects.filter(pk=self.journal_entry.pk).exists())
        self.assertEqual(
            SystemSettingsAuditLog.objects.filter(
                actor=self.owner,
                category="data",
                source="data_management_purge",
            ).count(),
            1,
        )


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    RESEND_API_KEY="",
)
class StaffApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user(
            username="portal-admin",
            password="staff-password",
            email="admin@example.com",
            is_staff=True,
        )
        self.staff.groups.add(Group.objects.get(name="Admin"))
        self.regular_user = get_user_model().objects.create_user(
            username="guest",
            password="guest-password",
        )
        self.category = Category.objects.create(name="Drinks")
        self.lodge = Lodge.objects.create(name="View Cottage", capacity=4)
        self.product = Product.objects.create(
            name="Resort Juice",
            category=self.category,
            price_ugx=5000,
        )

    def login_as_staff(self):
        response = self.client.post(
            "/api/v1/auth/token/",
            {"username": "portal-admin", "password": "staff-password"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {response.data['token']}"
        )

    def _configure_farm_ledger_accounts(self):
        suffix = uuid.uuid4().hex[:8].upper()
        receivable = FinanceAccount.objects.create(
            code=f"A{suffix}",
            name=f"Farm Receivable {suffix}",
            account_type=FinanceAccount.AccountType.ASSET,
        )
        revenue = FinanceAccount.objects.create(
            code=f"I{suffix}",
            name=f"Farm Revenue {suffix}",
            account_type=FinanceAccount.AccountType.INCOME,
        )
        expense = FinanceAccount.objects.create(
            code=f"E{suffix}",
            name=f"Farm Expense {suffix}",
            account_type=FinanceAccount.AccountType.EXPENSE,
        )
        settings_obj = PurchasingSettings.objects.filter(pk=1).first()
        if settings_obj is None:
            settings_obj = PurchasingSettings(
                inventory_account=receivable,
                grni_account=receivable,
                payable_account=receivable,
                cash_account=receivable,
                bank_account=receivable,
                expense_account=expense,
                tax_asset_account=receivable,
            )
        settings_obj.accounts_receivable_account = receivable
        settings_obj.sales_revenue_account = revenue
        settings_obj.save()
        return receivable, revenue

    def test_farm_sale_posts_revenue_at_fulfillment_and_payments_clear_receivable(self):
        receivable, revenue = self._configure_farm_ledger_accounts()
        cash_finance_account = PurchasingSettings.objects.get(pk=1).cash_account
        CashFinanceAccount.objects.create(
            name="Farm sales cash",
            kind=CashFinanceAccount.AccountKind.CASH,
            finance_account=cash_finance_account,
        )
        order = Order.objects.create(
            guest_name="Farm Customer",
            email="farm.customer@example.com",
            phone="+256700000001",
            order_type=Order.OrderType.FARM_SALE,
            location="Farm",
            status=Order.Status.READY,
            total_ugx=12000,
        )
        self.login_as_staff()

        early_payment = self.client.post(
            "/api/v1/staff/payments/",
            {
                "order_id": order.pk,
                "amount_ugx": 4000,
                "method": Payment.Method.CASH,
                "transaction_reference": "FARM-EARLY-1",
            },
            format="json",
        )
        self.assertEqual(early_payment.status_code, 400)

        fulfillment = self.client.patch(
            f"/api/v1/staff/orders/{order.pk}/",
            {"status": Order.Status.COMPLETED},
            format="json",
        )
        self.assertEqual(fulfillment.status_code, 200, fulfillment.data)
        sale_entry = JournalEntry.objects.get(
            source_type=JournalEntry.SourceType.FARM_SALE,
            source_id=order.pk,
        )
        self.assertEqual(
            sale_entry.lines.get(account=receivable).debit_ugx,
            12000,
        )
        self.assertEqual(
            sale_entry.lines.get(account=revenue).credit_ugx,
            12000,
        )

        payment_response = self.client.post(
            "/api/v1/staff/payments/",
            {
                "order_id": order.pk,
                "amount_ugx": 4000,
                "method": Payment.Method.CASH,
                "transaction_reference": "FARM-PAYMENT-1",
            },
            format="json",
        )
        self.assertEqual(payment_response.status_code, 201, payment_response.data)
        payment_entry = JournalEntry.objects.get(
            source_type=JournalEntry.SourceType.FARM_SALE_PAYMENT,
            source_id=payment_response.data["id"],
        )
        self.assertEqual(
            payment_entry.lines.get(account=receivable).credit_ugx,
            4000,
        )
        self.assertEqual(
            JournalLine.objects.filter(
                entry__source_type=JournalEntry.SourceType.FARM_SALE,
                entry__source_id=order.pk,
                account=revenue,
            ).count(),
            1,
        )

    def test_staff_page_access_is_role_based_and_superuser_managed(self):
        unassigned = get_user_model().objects.create_user(
            username="unassigned-staff",
            password="staff-password",
            is_staff=True,
        )
        self.client.force_authenticate(unassigned)
        denied_dashboard = self.client.get("/api/v1/staff/dashboard/")
        own_access = self.client.get("/api/v1/staff/page-access/")
        self.assertEqual(denied_dashboard.status_code, 403)
        self.assertIn("account", own_access.data["pages"])
        self.assertNotIn("expenses", own_access.data["pages"])
        self.assertNotIn("dashboard", own_access.data["pages"])
        self.assertEqual(
            self.client.get("/api/v1/staff/account-roles/page-access/").status_code,
            403,
        )

        role = Group.objects.get(name="Storekeeper")
        role_admin = get_user_model().objects.create_superuser(
            username="role-access-admin",
            password="staff-password",
            email="root@example.com",
        )
        self.client.force_authenticate(role_admin)
        matrix = self.client.get("/api/v1/staff/account-roles/page-access/")
        self.assertEqual(matrix.status_code, 200)
        self.assertNotIn("employee-self-service", matrix.data["pages"])
        created_role = self.client.post(
            "/api/v1/staff/account-roles/",
            {"name": " Receptionist "},
            format="json",
        )
        self.assertEqual(created_role.status_code, 201)
        self.assertEqual(created_role.data["name"], "Receptionist")
        self.assertEqual(created_role.data["pages"], [])
        duplicate_role = self.client.post(
            "/api/v1/staff/account-roles/",
            {"name": "receptionist"},
            format="json",
        )
        self.assertEqual(duplicate_role.status_code, 400)
        custom_role_pages = self.client.put(
            f"/api/v1/staff/account-roles/{created_role.data['id']}/page-access/",
            {"pages": ["customers", "employee-self-service"]},
            format="json",
        )
        self.assertEqual(custom_role_pages.status_code, 200)
        self.assertEqual(custom_role_pages.data["pages"], ["customers"])
        unsupported_role_page = self.client.put(
            f"/api/v1/staff/account-roles/{created_role.data['id']}/page-access/",
            {"pages": ["unsupported-page"]},
            format="json",
        )
        self.assertEqual(unsupported_role_page.status_code, 400)
        updated = self.client.put(
            f"/api/v1/staff/account-roles/{role.pk}/page-access/",
            {"pages": ["products"]},
            format="json",
        )
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(
            SystemSettingsAuditLog.objects.filter(
                category="role_page_access",
                target_id=str(role.pk),
            ).exists()
        )

        storekeeper = get_user_model().objects.create_user(
            username="stock-staff",
            password="staff-password",
            is_staff=True,
        )
        storekeeper.groups.add(role)
        self.client.force_authenticate(storekeeper)
        self.assertEqual(self.client.get("/api/v1/staff/products/").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/staff/orders/").status_code, 403)

    def test_staff_can_delete_unlinked_catalog_records(self):
        self.login_as_staff()

        product_response = self.client.delete(
            f"/api/v1/staff/products/{self.product.pk}/"
        )
        category_response = self.client.delete(
            f"/api/v1/staff/categories/{self.category.pk}/"
        )
        lodge_response = self.client.delete(
            f"/api/v1/staff/lodges/{self.lodge.pk}/"
        )

        self.assertEqual(product_response.status_code, 204)
        self.assertEqual(category_response.status_code, 204)
        self.assertEqual(lodge_response.status_code, 204)
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())
        self.assertFalse(Category.objects.filter(pk=self.category.pk).exists())
        self.assertFalse(Lodge.objects.filter(pk=self.lodge.pk).exists())

    def test_staff_cannot_delete_category_with_menu_items(self):
        self.login_as_staff()

        response = self.client.delete(
            f"/api/v1/staff/categories/{self.category.pk}/"
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("menu items", str(response.data["detail"]))
        self.assertTrue(Category.objects.filter(pk=self.category.pk).exists())

    def test_nested_categories_and_multiple_menu_item_assignments_are_safe(self):
        self.login_as_staff()
        rolex = self.client.post(
            "/api/v1/staff/categories/",
            {
                "name": "ROLEX MENU",
                "slug": "",
                "parent": None,
                "is_visible": True,
            },
            format="json",
        )
        self.assertEqual(rolex.status_code, 201, rolex.data)
        self.assertEqual(rolex.data["slug"], "rolex-menu")
        self.assertEqual(rolex.data["path"], "/rolex-menu")
        rolex_collision = self.client.post(
            "/api/v1/staff/categories/",
            {"name": "ROLEX-MENU", "slug": "", "is_visible": True},
            format="json",
        )
        self.assertEqual(rolex_collision.status_code, 201, rolex_collision.data)
        self.assertEqual(rolex_collision.data["slug"], "rolex-menu-2")

        parent = Category.objects.create(name="Lunch meals", slug="lunch-meal")
        child = Category.objects.create(
            name="Sandwiches",
            slug="sandwiches",
            parent=parent,
        )
        grandchild_response = self.client.post(
            "/api/v1/staff/categories/",
            {
                "name": "Toasted sandwiches",
                "parent": child.pk,
                "is_visible": True,
            },
            format="json",
        )
        self.assertEqual(grandchild_response.status_code, 201, grandchild_response.data)
        grandchild = Category.objects.get(pk=grandchild_response.data["id"])
        self.assertEqual(
            grandchild_response.data["path"],
            "/lunch-meal/sandwiches/toasted-sandwiches",
        )
        invalid_reparent = self.client.patch(
            f"/api/v1/staff/categories/{parent.pk}/",
            {"parent": grandchild.pk},
            format="json",
        )
        self.assertEqual(invalid_reparent.status_code, 400)
        second_category = Category.objects.create(name="Healthy options")
        product = Product.objects.create(
            name="Fruit salad",
            category=parent,
            price_ugx=8000,
        )
        product.categories.add(child, second_category)

        category_rows = self.client.get("/api/v1/staff/categories/").data
        parent_row = next(row for row in category_rows if row["id"] == parent.pk)
        child_row = next(row for row in category_rows if row["id"] == child.pk)
        grandchild_row = next(row for row in category_rows if row["id"] == grandchild.pk)
        self.assertEqual(parent_row["path"], "/lunch-meal")
        self.assertEqual(parent_row["total_item_count"], 1)
        self.assertEqual(child_row["path"], "/lunch-meal/sandwiches")
        self.assertEqual(child_row["item_count"], 1)
        self.assertEqual(
            grandchild_row["path"],
            "/lunch-meal/sandwiches/toasted-sandwiches",
        )

        created = self.client.post(
            "/api/v1/staff/products/",
            {
                "name": "Breakfast wrap",
                "category_id": parent.pk,
                "category_ids": [parent.pk, child.pk, grandchild.pk, second_category.pk],
                "price_ugx": 9000,
                "is_menu_visible": False,
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        created_product = Product.objects.get(pk=created.data["id"])
        self.assertFalse(created_product.is_menu_visible)
        self.assertEqual(created_product.categories.count(), 4)
        self.assertEqual(
            set(created.data["category_ids"]),
            {parent.pk, child.pk, grandchild.pk, second_category.pk},
        )
        self.assertEqual(Product.objects.filter(name="Breakfast wrap").count(), 1)

        multipart_created = self.client.post(
            "/api/v1/staff/products/",
            {
                "name": "Fruit plate",
                "category_id": str(parent.pk),
                "category_ids": json.dumps([parent.pk, second_category.pk]),
                "price_ugx": "7000",
            },
            format="multipart",
        )
        self.assertEqual(multipart_created.status_code, 201, multipart_created.data)
        self.assertEqual(
            set(multipart_created.data["category_ids"]),
            {parent.pk, second_category.pk},
        )

        nested_category = self.client.post(
            "/api/v1/staff/categories/",
            {
                "name": "Cold sandwiches",
                "slug": "too-deep",
                "parent": child.pk,
                "is_visible": True,
            },
            format="json",
        )
        self.assertEqual(nested_category.status_code, 201, nested_category.data)
        self.assertEqual(
            nested_category.data["path"],
            "/lunch-meal/sandwiches/too-deep",
        )

        self.assertEqual(
            self.client.delete(f"/api/v1/staff/categories/{child.pk}/").status_code,
            204,
        )
        created_product.refresh_from_db()
        self.assertTrue(created_product.categories.filter(pk=parent.pk).exists())
        self.assertFalse(created_product.categories.filter(pk=child.pk).exists())

        disposable_parent = Category.objects.create(name="Temporary section")
        disposable_child = Category.objects.create(
            name="Temporary subcategory",
            parent=disposable_parent,
        )
        created_product.categories.add(disposable_child)
        deleted = self.client.delete(
            f"/api/v1/staff/categories/{disposable_parent.pk}/"
        )
        self.assertEqual(deleted.status_code, 204, deleted.data)
        self.assertFalse(Category.objects.filter(pk=disposable_child.pk).exists())
        self.assertTrue(Product.objects.filter(pk=created_product.pk).exists())
        self.assertFalse(
            created_product.categories.filter(pk=disposable_parent.pk).exists()
        )

    def test_staff_can_delete_menu_item_linked_to_historical_order_and_invoice(self):
        order = Order.objects.create(
            guest_name="Guest",
            phone="+256700000001",
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
            status=Order.Status.COMPLETED,
        )
        order_item = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=self.product.price_ugx,
            quantity=1,
            line_total_ugx=self.product.price_ugx,
        )
        document = SalesDocument.objects.create(
            category=SalesDocument.Category.MENU,
            document_date=date.today(),
            payment_method=Payment.Method.CASH,
            total_ugx=self.product.price_ugx,
        )
        document_line = SalesDocumentLine.objects.create(
            document=document,
            product=self.product,
            description=self.product.name,
            quantity=1,
            unit_cost_ugx=self.product.price_ugx,
            line_total_ugx=self.product.price_ugx,
        )
        self.login_as_staff()

        response = self.client.delete(
            f"/api/v1/staff/products/{self.product.pk}/"
        )

        self.assertEqual(response.status_code, 204, response.data)
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())
        order_item.refresh_from_db()
        document_line.refresh_from_db()
        self.assertIsNone(order_item.product_id)
        self.assertEqual(order_item.product_name, "Resort Juice")
        self.assertEqual(order_item.unit_price_ugx, 5000)
        self.assertEqual(order_item.line_total_ugx, 5000)
        self.assertIsNone(document_line.product_id)
        self.assertEqual(document_line.description, "Resort Juice")
        self.assertEqual(document_line.line_total_ugx, 5000)

    def test_staff_cannot_delete_menu_item_linked_to_active_order(self):
        order = Order.objects.create(
            guest_name="Guest",
            phone="+256700000001",
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
            status=Order.Status.NEW,
        )
        order_item = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=self.product.price_ugx,
            quantity=1,
            line_total_ugx=self.product.price_ugx,
        )
        self.login_as_staff()

        response = self.client.delete(
            f"/api/v1/staff/products/{self.product.pk}/"
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("active orders", str(response.data["detail"]))
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        order_item.refresh_from_db()
        self.assertEqual(order_item.product_id, self.product.pk)

    def test_superuser_can_delete_menu_item_linked_to_active_order(self):
        order = Order.objects.create(
            guest_name="Guest",
            phone="+256700000001",
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
            status=Order.Status.NEW,
        )
        order_item = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=self.product.price_ugx,
            quantity=1,
            line_total_ugx=self.product.price_ugx,
        )
        cart = GuestCart.objects.create(token_digest="delete-linked-cart")
        cart_item = GuestCartItem.objects.create(
            cart=cart,
            product=self.product,
            quantity=1,
        )
        review_request = ReviewRequest.objects.create(
            customer_name="Guest",
            product=self.product,
            token_digest="delete-linked-review-request",
        )
        review = CustomerReview.objects.create(
            product=self.product,
            review_request=review_request,
            reviewer_name="Guest",
            rating=5,
            comment="Great",
        )
        recipe = Recipe.objects.create(product=self.product, name="Resort Juice Recipe")
        RecipeVersion.objects.create(recipe=recipe, version=1)
        RecipeCostHistory.objects.create(
            recipe=recipe,
            ingredient_cost_ugx=100,
            other_cost_ugx=50,
            total_cost_ugx=150,
            reason="test",
        )
        label_batch = LabelBatch.objects.create(
            reference="DELETE-TEST-BATCH",
            product=self.product,
            code_type=LabelBatch.CodeType.BARCODE,
            quantity_generated=1,
        )
        label_identifier = LabelIdentifier.objects.create(
            batch=label_batch,
            product=self.product,
            identifier="DELETE-TEST-LABEL",
            qr_payload="DELETE-TEST-LABEL",
        )
        admin = get_user_model().objects.create_superuser(
            username="catalog-delete-admin",
            password="staff-password",
            email="catalog-delete-admin@example.com",
        )
        self.client.force_authenticate(user=admin)

        response = self.client.delete(
            f"/api/v1/staff/products/{self.product.pk}/"
        )

        self.assertEqual(response.status_code, 204, response.data)
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())
        order_item.refresh_from_db()
        self.assertIsNone(order_item.product_id)
        self.assertEqual(order_item.product_name, "Resort Juice")
        self.assertEqual(order_item.unit_price_ugx, 5000)
        self.assertEqual(order_item.line_total_ugx, 5000)
        self.assertFalse(GuestCartItem.objects.filter(pk=cart_item.pk).exists())
        self.assertFalse(CustomerReview.objects.filter(pk=review.pk).exists())
        self.assertFalse(ReviewRequest.objects.filter(pk=review_request.pk).exists())
        self.assertFalse(Recipe.objects.filter(pk=recipe.pk).exists())
        self.assertFalse(RecipeVersion.objects.filter(recipe=recipe).exists())
        self.assertFalse(RecipeCostHistory.objects.filter(recipe=recipe).exists())
        self.assertFalse(LabelBatch.objects.filter(pk=label_batch.pk).exists())
        self.assertFalse(LabelIdentifier.objects.filter(pk=label_identifier.pk).exists())

    def test_staff_cannot_delete_cottage_with_reservation(self):
        LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Guest",
            phone="+256700000001",
            check_in=date.today(),
            check_out=date.today() + timedelta(days=1),
        )
        self.login_as_staff()

        response = self.client.delete(
            f"/api/v1/staff/lodges/{self.lodge.pk}/"
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("reservations", str(response.data["detail"]))
        self.assertTrue(Lodge.objects.filter(pk=self.lodge.pk).exists())

    def test_staff_order_list_filters_by_customer_status_date_and_month(self):
        matching_order = Order.objects.create(
            guest_name="Alice Guest",
            phone="+256700000010",
            email="alice@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
            status=Order.Status.NEW,
        )
        different_status = Order.objects.create(
            guest_name="Alice Guest",
            phone="+256700000010",
            order_type=Order.OrderType.DINE_IN,
            location="Table 2",
            status=Order.Status.READY,
        )
        different_month = Order.objects.create(
            guest_name="Alice Guest",
            phone="+256700000010",
            order_type=Order.OrderType.DINE_IN,
            location="Table 3",
        )
        may_tenth = timezone.make_aware(datetime(2025, 5, 10, 12))
        june_tenth = timezone.make_aware(datetime(2025, 6, 10, 12))
        Order.objects.filter(pk=matching_order.pk).update(created_at=may_tenth)
        Order.objects.filter(pk=different_status.pk).update(created_at=may_tenth)
        Order.objects.filter(pk=different_month.pk).update(created_at=june_tenth)
        self.login_as_staff()

        month_response = self.client.get(
            "/api/v1/staff/orders/",
            {"q": "alice@example.com", "status": "new", "month": "2025-05"},
        )
        date_response = self.client.get(
            "/api/v1/staff/orders/",
            {"q": "256700000010", "date": "2025-05-10"},
        )
        invalid_date_response = self.client.get(
            "/api/v1/staff/orders/",
            {"date": "2025-05-10", "month": "2025-05"},
        )

        self.assertEqual(month_response.status_code, 200)
        self.assertEqual([o["id"] for o in month_response.data], [matching_order.pk])
        self.assertEqual(date_response.status_code, 200)
        self.assertEqual(
            {o["id"] for o in date_response.data},
            {matching_order.pk, different_status.pk},
        )
        self.assertEqual(invalid_date_response.status_code, 400)

    def test_staff_can_archive_orders_and_preserve_payment_history(self):
        unpaid_order = Order.objects.create(
            guest_name="Unpaid Guest",
            phone="+256700000011",
            order_type=Order.OrderType.DINE_IN,
            location="Table 4",
        )
        paid_order = Order.objects.create(
            guest_name="Paid Guest",
            phone="+256700000012",
            order_type=Order.OrderType.DINE_IN,
            location="Table 5",
        )
        payment = Payment.objects.create(
            order=paid_order,
            amount_ugx=5000,
            method=Payment.Method.CASH,
            transaction_reference="ORDER-DELETE-TEST-PAYMENT",
        )
        receipt = PaymentReceipt.objects.create(
            payment=payment,
            number="ARCHIVE-RECEIPT-001",
            verification_token_digest="archive-receipt-verification-token",
            total_due_ugx=5000,
            paid_to_date_ugx=5000,
            balance_ugx=0,
            pdf_data=b"",
        )
        payload = {"ids": [unpaid_order.pk, paid_order.pk]}

        unauthenticated_response = self.client.delete(
            "/api/v1/staff/orders/", payload, format="json"
        )
        self.assertEqual(unauthenticated_response.status_code, 401)

        self.login_as_staff()
        archive_response = self.client.delete(
            "/api/v1/staff/orders/", payload, format="json"
        )
        self.assertEqual(archive_response.status_code, 200)
        self.assertEqual(archive_response.data["archived_count"], 2)
        self.assertTrue(Order.objects.filter(pk=unpaid_order.pk).exists())
        self.assertTrue(Order.objects.filter(pk=paid_order.pk).exists())
        self.assertTrue(
            Order.objects.filter(
                pk=unpaid_order.pk,
                archived_at__isnull=False,
            ).exists()
        )
        self.assertTrue(
            Order.objects.filter(
                pk=paid_order.pk,
                archived_at__isnull=False,
            ).exists()
        )
        self.assertTrue(Payment.objects.filter(pk=payment.pk, order=paid_order).exists())
        self.assertTrue(
            PaymentReceipt.objects.filter(pk=receipt.pk, payment=payment).exists()
        )

        orders_response = self.client.get("/api/v1/staff/orders/")
        dashboard_response = self.client.get("/api/v1/staff/dashboard/")
        self.assertEqual(orders_response.status_code, 200)
        self.assertEqual(orders_response.data, [])
        self.assertEqual(dashboard_response.status_code, 200)
        self.assertEqual(dashboard_response.data["orders_total"], 0)

    def test_dashboard_activity_trend_uses_daily_order_and_reservation_records(self):
        today = timezone.localdate()
        recent_order = Order.objects.create(
            guest_name="Recent Guest",
            phone="+256700000021",
            order_type=Order.OrderType.DINE_IN,
            location="Table 6",
        )
        older_order = Order.objects.create(
            guest_name="Older Guest",
            phone="+256700000022",
            order_type=Order.OrderType.DINE_IN,
            location="Table 7",
        )
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Trend Guest",
            phone="+256700000023",
            check_in=today + timedelta(days=1),
            check_out=today + timedelta(days=2),
        )
        recent_date = today - timedelta(days=1)
        older_date = today - timedelta(days=5)
        outside_range_date = today - timedelta(days=14)
        Order.objects.filter(pk=recent_order.pk).update(
            created_at=timezone.make_aware(
                datetime.combine(recent_date, datetime.min.time())
            )
        )
        Order.objects.filter(pk=older_order.pk).update(
            created_at=timezone.make_aware(
                datetime.combine(outside_range_date, datetime.min.time())
            )
        )
        LodgeReservation.objects.filter(pk=reservation.pk).update(
            created_at=timezone.make_aware(
                datetime.combine(older_date, datetime.min.time())
            )
        )
        self.login_as_staff()

        response = self.client.get("/api/v1/staff/dashboard/")

        self.assertEqual(response.status_code, 200)
        trend = {entry["date"]: entry for entry in response.data["activity_trend"]}
        self.assertEqual(len(trend), 14)
        self.assertEqual(trend[recent_date.isoformat()]["orders"], 1)
        self.assertEqual(trend[recent_date.isoformat()]["reservations"], 0)
        self.assertEqual(trend[older_date.isoformat()]["orders"], 0)
        self.assertEqual(trend[older_date.isoformat()]["reservations"], 1)
        self.assertNotIn(outside_range_date.isoformat(), trend)

    def test_reservation_unread_count_is_per_staff_and_clears_when_marked_read(self):
        today = timezone.localdate()
        LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Unread Reservation",
            phone="+256700000099",
            check_in=today + timedelta(days=1),
            check_out=today + timedelta(days=2),
        )
        self.login_as_staff()

        unread = self.client.get("/api/v1/staff/reservations/unread/")
        marked = self.client.post(
            "/api/v1/staff/reservations/mark-read/",
            {},
            format="json",
        )
        cleared = self.client.get("/api/v1/staff/reservations/unread/")

        self.assertEqual(unread.status_code, 200)
        self.assertEqual(unread.data["count"], 1)
        self.assertEqual(marked.status_code, 200)
        self.assertEqual(marked.data["marked_read"], 1)
        self.assertEqual(cleared.data["count"], 0)
        self.assertEqual(StaffReservationRead.objects.count(), 1)

        LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="New Unread Reservation",
            phone="+256700000098",
            check_in=today + timedelta(days=3),
            check_out=today + timedelta(days=4),
        )
        self.assertEqual(
            self.client.get("/api/v1/staff/reservations/unread/").data["count"],
            1,
        )

        second_staff = get_user_model().objects.create_user(
            username="second-reservation-staff",
            password="staff-password",
            is_staff=True,
        )
        second_staff.groups.add(Group.objects.get(name="Admin"))
        other_client = APIClient()
        other_client.force_authenticate(second_staff)
        self.assertEqual(
            other_client.get("/api/v1/staff/reservations/unread/").data["count"],
            2,
        )

    def test_staff_without_reservation_access_cannot_mark_reservations_read(self):
        unassigned = get_user_model().objects.create_user(
            username="unassigned-reservation-staff",
            password="staff-password",
            is_staff=True,
        )
        self.client.force_authenticate(unassigned)

        response = self.client.post(
            "/api/v1/staff/reservations/mark-read/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 403)

    @override_settings(
        VAPID_PUBLIC_KEY="public-key",
        VAPID_PRIVATE_KEY="private-key",
        VAPID_SUBJECT="mailto:admin@example.com",
    )
    @patch("core.push_notifications.webpush")
    def test_reservation_push_targets_the_reservation_reference(self, webpush_mock):
        today = timezone.localdate()
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Push Reservation",
            phone="+256700000097",
            check_in=today + timedelta(days=1),
            check_out=today + timedelta(days=2),
        )
        StaffPushSubscription.objects.create(
            user=self.staff,
            endpoint="https://push.example.com/subscription",
            p256dh="test-p256dh",
            auth="test-auth",
        )

        with self.captureOnCommitCallbacks(execute=True):
            notify_new_reservation(reservation)

        payload = json.loads(webpush_mock.call_args.kwargs["data"])
        self.assertEqual(payload["page"], "reservations")
        self.assertEqual(payload["reservation_reference"], reservation.reference)

    def test_staff_can_read_reply_and_clear_unread_customer_chat(self):
        conversation = ChatConversation.objects.create(
            guest_name="Chat Guest",
            email="chat-guest@example.com",
        )
        customer_message = ChatMessage.objects.create(
            conversation=conversation,
            sender=ChatMessage.Sender.CUSTOMER,
            body="Is the lodge available?",
        )
        self.assertEqual(
            self.client.get("/api/v1/staff/chats/").status_code,
            401,
        )
        self.login_as_staff()

        inbox_response = self.client.get("/api/v1/staff/chats/")
        unread_response = self.client.get("/api/v1/staff/chats/unread/")
        messages_response = self.client.get(
            f"/api/v1/staff/chats/{conversation.pk}/messages/"
        )
        reply_response = self.client.post(
            f"/api/v1/staff/chats/{conversation.pk}/messages/send/",
            {"body": "Yes, we can help with that."},
            format="json",
        )
        updated_unread_response = self.client.get("/api/v1/staff/chats/unread/")

        self.assertEqual(inbox_response.status_code, 200)
        self.assertEqual(inbox_response.data[0]["id"], conversation.pk)
        self.assertEqual(inbox_response.data[0]["unread_count"], 1)
        self.assertEqual(unread_response.data["count"], 1)
        self.assertEqual(messages_response.status_code, 200)
        self.assertEqual(messages_response.data["messages"][0]["id"], customer_message.pk)
        customer_message.refresh_from_db()
        self.assertIsNotNone(customer_message.staff_read_at)
        self.assertEqual(reply_response.status_code, 201)
        self.assertEqual(reply_response.data["sender"], ChatMessage.Sender.STAFF)
        self.assertEqual(updated_unread_response.data["count"], 0)

    def test_staff_can_register_and_remove_a_push_subscription(self):
        self.assertEqual(
            self.client.get("/api/v1/staff/push/vapid-public-key/").status_code,
            401,
        )
        self.login_as_staff()
        with override_settings(
            VAPID_PUBLIC_KEY="public-key",
            VAPID_PRIVATE_KEY="private-key",
            VAPID_SUBJECT="mailto:admin@kalitusi.com",
        ):
            public_key = self.client.get("/api/v1/staff/push/vapid-public-key/")
            self.assertEqual(public_key.status_code, 200)
            self.assertEqual(public_key.data["public_key"], "public-key")

            payload = {
                "endpoint": "https://fcm.googleapis.com/fcm/send/test-endpoint",
                "keys": {"p256dh": "public-subscription-key", "auth": "auth-secret"},
            }
            response = self.client.post(
                "/api/v1/staff/push/subscriptions/", payload, format="json"
            )
            self.assertEqual(response.status_code, 201)
            self.assertTrue(
                StaffPushSubscription.objects.filter(user=self.staff).exists()
            )
            denied = self.client.post(
                "/api/v1/staff/push/subscriptions/",
                {
                    **payload,
                    "endpoint": "https://example.com/not-a-push-service",
                },
                format="json",
            )
            self.assertEqual(denied.status_code, 400)

            deleted = self.client.delete(
                "/api/v1/staff/push/subscriptions/",
                {"endpoint": payload["endpoint"]},
                format="json",
            )
            self.assertEqual(deleted.status_code, 204)
            self.assertFalse(
                StaffPushSubscription.objects.filter(user=self.staff).exists()
            )

    def test_staff_cancellation_reasons_are_saved_and_returned(self):
        self.login_as_staff()
        order = Order.objects.create(
            guest_name="Cancellation Guest",
            phone="+256700000009",
            order_type=Order.OrderType.DINE_IN,
            location="Table 4",
        )
        missing_order_reason = self.client.patch(
            f"/api/v1/staff/orders/{order.id}/",
            {"status": Order.Status.CANCELLED},
            format="json",
        )
        self.assertEqual(missing_order_reason.status_code, 400)
        self.assertIn("cancellation_reason", missing_order_reason.data)
        order_response = self.client.patch(
            f"/api/v1/staff/orders/{order.id}/",
            {
                "status": Order.Status.CANCELLED,
                "cancellation_reason": "Guest changed their plans.",
            },
            format="json",
        )
        self.assertEqual(order_response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.cancellation_reason, "Guest changed their plans.")

        order_listing = self.client.get("/api/v1/staff/orders/")
        self.assertEqual(order_listing.status_code, 200)
        self.assertEqual(
            order_listing.data[0]["cancellation_reason"],
            "Guest changed their plans.",
        )

        check_in = date.today() + timedelta(days=30)
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Cancellation Guest",
            phone="+256700000009",
            check_in=check_in,
            check_out=check_in + timedelta(days=2),
            status=LodgeReservation.Status.CONFIRMED,
        )
        missing_reservation_reason = self.client.patch(
            f"/api/v1/staff/reservations/{reservation.id}/",
            {"status": LodgeReservation.Status.CANCELLED},
            format="json",
        )
        self.assertEqual(missing_reservation_reason.status_code, 400)
        self.assertIn("cancellation_reason", missing_reservation_reason.data)
        reservation_response = self.client.patch(
            f"/api/v1/staff/reservations/{reservation.id}/",
            {
                "status": LodgeReservation.Status.CANCELLED,
                "cancellation_reason": "Guest requested a cancellation.",
            },
            format="json",
        )
        self.assertEqual(reservation_response.status_code, 200)
        reservation.refresh_from_db()
        self.assertEqual(
            reservation.cancellation_reason,
            "Guest requested a cancellation.",
        )
        self.assertEqual(
            reservation_response.data["cancellation_reason"],
            "Guest requested a cancellation.",
        )

    def test_staff_can_update_profile_and_change_password(self):
        self.login_as_staff()
        old_token = Token.objects.get(user=self.staff).key

        response = self.client.get("/api/v1/staff/account/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["must_change_password"])

        response = self.client.patch(
            "/api/v1/staff/account/",
            {"first_name": "Resort", "last_name": "Manager", "email": "manager@example.com"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["first_name"], "Resort")
        self.assertEqual(response.data["email"], "manager@example.com")

        response = self.client.post(
            "/api/v1/staff/account/password/verify/",
            {"current_password": "wrong-password"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/api/v1/staff/account/password/verify/",
            {"current_password": "staff-password"},
            format="json",
        )
        self.assertEqual(response.status_code, 204)

        response = self.client.post(
            "/api/v1/staff/account/password/",
            {
                "current_password": "staff-password",
                "new_password": "SecureStaffPassphrase!47",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.data["token"], old_token)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.check_password("SecureStaffPassphrase!47"))
        self.assertNotIn(old_token, Token.objects.values_list("key", flat=True))

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {response.data['token']}")
        self.assertEqual(self.client.get("/api/v1/staff/dashboard/").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/staff/accounts/").status_code, 403)

    def test_superuser_can_create_staff_with_forced_temporary_password(self):
        superuser = get_user_model().objects.create_superuser(
            username="portal-owner",
            email="owner@example.com",
            password="owner-password",
        )
        owner_client = APIClient()
        login = owner_client.post(
            "/api/v1/auth/token/",
            {"username": "portal-owner", "password": "owner-password"},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        owner_client.credentials(HTTP_AUTHORIZATION=f"Token {login.data['token']}")

        response = owner_client.post(
            "/api/v1/staff/accounts/",
            {
                "username": "new-server",
                "email": "server@example.com",
                "first_name": "Dining",
                "last_name": "Staff",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        staff_data = response.data["staff"]
        temporary_password = response.data["temporary_password"]
        self.assertEqual(len(temporary_password), 8)
        self.assertEqual(staff_data["username"], "new-server")
        self.assertTrue(staff_data["must_change_password"])
        self.assertFalse(staff_data["is_superuser"])
        self.assertTrue(get_user_model().objects.get(username="new-server").is_staff)
        self.assertTrue(superuser.is_superuser)

        new_staff_client = APIClient()
        login = new_staff_client.post(
            "/api/v1/auth/token/",
            {"username": "new-server", "password": temporary_password},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        self.assertTrue(login.data["must_change_password"])
        new_staff_client.credentials(HTTP_AUTHORIZATION=f"Token {login.data['token']}")
        self.assertEqual(
            new_staff_client.get("/api/v1/staff/dashboard/").status_code,
            403,
        )
        self.assertEqual(new_staff_client.get("/api/v1/staff/account/").status_code, 200)

        changed = new_staff_client.post(
            "/api/v1/staff/account/password/",
            {
                "current_password": temporary_password,
                "new_password": "NewServerPassphrase!29",
            },
            format="json",
        )
        self.assertEqual(changed.status_code, 200)
        profile = StaffProfile.objects.get(user__username="new-server")
        self.assertFalse(profile.must_change_password)
        new_staff_client.credentials(HTTP_AUTHORIZATION=f"Token {changed.data['token']}")
        self.assertEqual(
            new_staff_client.get("/api/v1/staff/dashboard/").status_code,
            403,
        )

    def test_superuser_can_reset_password_and_deactivate_staff(self):
        owner = get_user_model().objects.create_superuser(
            username="account-owner",
            email="owner@example.com",
            password="owner-password",
        )
        owner_client = APIClient()
        login = owner_client.post(
            "/api/v1/auth/token/",
            {"username": owner.username, "password": "owner-password"},
            format="json",
        )
        owner_client.credentials(HTTP_AUTHORIZATION=f"Token {login.data['token']}")
        staff = get_user_model().objects.create_user(
            username="team-member",
            password="initial-password",
            is_staff=True,
        )
        staff.groups.add(Group.objects.get(name="Admin"))
        staff_token = Token.objects.create(user=staff)
        staff_client = APIClient()
        staff_client.credentials(HTTP_AUTHORIZATION=f"Token {staff_token.key}")

        response = owner_client.post(
            f"/api/v1/staff/accounts/{staff.pk}/reset-password/",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["temporary_password"]), 8)
        self.assertTrue(response.data["staff"]["must_change_password"])
        self.assertFalse(Token.objects.filter(user=staff).exists())
        self.assertEqual(staff_client.get("/api/v1/staff/dashboard/").status_code, 401)

        response = owner_client.patch(
            f"/api/v1/staff/accounts/{staff.pk}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        staff.refresh_from_db()
        self.assertFalse(staff.is_active)

        response = owner_client.patch(
            f"/api/v1/staff/accounts/{owner.pk}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(get_user_model().objects.filter(pk=staff.pk).exists())

    def test_only_superusers_can_delete_staff_accounts_and_protected_history_is_preserved(self):
        owner = get_user_model().objects.create_superuser(
            username="delete-owner",
            email="delete-owner@example.com",
            password="owner-password",
        )
        owner_client = APIClient()
        owner_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=owner).key}"
        )
        staff = get_user_model().objects.create_user(
            username="deletable-staff",
            password="initial-password",
            is_staff=True,
        )
        StaffProfile.objects.create(user=staff)
        staff_token = Token.objects.create(user=staff)
        employee = FinanceEmployee.objects.create(
            name="Linked Staff Member",
            employee_number="DELETE-LINK-001",
            user=staff,
        )

        self.login_as_staff()
        denied = self.client.delete(f"/api/v1/staff/accounts/{staff.pk}/")
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(get_user_model().objects.filter(pk=staff.pk).exists())

        deleted = owner_client.delete(f"/api/v1/staff/accounts/{staff.pk}/")
        self.assertEqual(deleted.status_code, 204, deleted.data)
        self.assertFalse(get_user_model().objects.filter(pk=staff.pk).exists())
        self.assertFalse(Token.objects.filter(pk=staff_token.pk).exists())
        self.assertFalse(StaffProfile.objects.filter(user_id=staff.pk).exists())
        employee.refresh_from_db()
        self.assertIsNone(employee.user_id)
        deletion_audit = SystemSettingsAuditLog.objects.get(
            actor=owner,
            category="users",
            target_type="user",
            target_id=str(staff.pk),
            source="account_delete",
        )
        self.assertEqual(
            deletion_audit.changes["deleted"]["old"]["username"],
            "deletable-staff",
        )

        protected_staff = get_user_model().objects.create_user(
            username="protected-staff",
            password="initial-password",
            is_staff=True,
        )
        SystemSettingsAuditLog.objects.create(
            actor=protected_staff,
            category="users",
            target_type="user",
            target_id=str(protected_staff.pk),
            changes={},
            source="test",
        )
        rejected = owner_client.delete(
            f"/api/v1/staff/accounts/{protected_staff.pk}/"
        )
        self.assertEqual(rejected.status_code, 409, rejected.data)
        self.assertTrue(get_user_model().objects.filter(pk=protected_staff.pk).exists())
        self.assertFalse(
            SystemSettingsAuditLog.objects.filter(
                actor=owner,
                target_id=str(protected_staff.pk),
                source="account_delete",
            ).exists()
        )

        superuser_delete = owner_client.delete(
            f"/api/v1/staff/accounts/{owner.pk}/"
        )
        self.assertEqual(superuser_delete.status_code, 403)
        self.assertTrue(get_user_model().objects.filter(pk=owner.pk).exists())

    def test_staff_login_rejects_non_staff_users(self):
        response = self.client.post(
            "/api/v1/auth/token/",
            {"username": "guest", "password": "guest-password"},
            format="json",
        )
        self.assertEqual(response.status_code, 401)

    def test_staff_endpoints_require_staff_token(self):
        response = self.client.get("/api/v1/staff/products/")
        self.assertEqual(response.status_code, 401)
        response = self.client.get("/api/v1/staff/reservations/calendar/")
        self.assertEqual(response.status_code, 401)
        response = self.client.post("/api/v1/staff/lodge-blockouts/", {}, format="json")
        self.assertEqual(response.status_code, 401)

        self.client.force_authenticate(user=self.regular_user)
        response = self.client.get("/api/v1/staff/products/")
        self.assertEqual(response.status_code, 403)
        response = self.client.get("/api/v1/staff/reservations/")
        self.assertEqual(response.status_code, 403)

    def test_staff_can_create_and_edit_products(self):
        self.login_as_staff()
        response = self.client.post(
            "/api/v1/staff/products/",
            {
                "name": "Lake Smoothie",
                "category_id": self.category.id,
                "description": "Fresh fruit",
                "price_ugx": 8000,
                "image_url": "",
                "is_available": True,
                "is_featured": False,
                "sort_order": 0,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        product_id = response.data["id"]
        self.assertEqual(response.data["category_id"], self.category.id)

        response = self.client.patch(
            f"/api/v1/staff/products/{product_id}/",
            {"price_ugx": 9000},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["price_ugx"], 9000)

    def test_staff_category_serialization_uses_constant_number_of_queries(self):
        child = Category.objects.create(name="Cold Drinks", parent=self.category)
        other = Category.objects.create(name="Food")
        product = Product.objects.create(
            name="Orange Juice",
            category=child,
            price_ugx=6000,
        )
        product.categories.add(other)
        categories = Category.objects.select_related("parent").annotate(
            item_count=Count("menu_items", distinct=True)
        )

        with self.assertNumQueries(4):
            rows = StaffCategorySerializer(categories, many=True).data

        parent_row = next(row for row in rows if row["id"] == self.category.pk)
        self.assertEqual(parent_row["path"], f"/{self.category.slug}")
        self.assertEqual(parent_row["total_item_count"], 2)

    def test_staff_product_serialization_does_not_query_each_category_path(self):
        child = Category.objects.create(name="Cold Drinks", parent=self.category)
        self.product.categories.add(child)
        products = Product.objects.select_related("category").prefetch_related(
            "categories"
        )

        with self.assertNumQueries(3):
            rows = StaffProductSerializer(products, many=True).data

        child_row = next(
            category for category in rows[0]["categories"] if category["id"] == child.pk
        )
        self.assertEqual(child_row["path"], f"/{self.category.slug}/{child.slug}")

    def test_staff_products_can_be_filtered_by_category_and_descendants(self):
        self.login_as_staff()
        child = Category.objects.create(name="Cold Drinks", parent=self.category)
        grandchild = Category.objects.create(name="Juice", parent=child)
        other_category = Category.objects.create(name="Food")
        descendant_product = Product.objects.create(
            name="Orange Juice",
            category=grandchild,
            price_ugx=6000,
        )
        secondary_category_product = Product.objects.create(
            name="Juice Special",
            category=other_category,
            price_ugx=7000,
        )
        secondary_category_product.categories.add(child)
        outside_product = Product.objects.create(
            name="Lunch",
            category=other_category,
            price_ugx=10000,
        )

        response = self.client.get(
            f"/api/v1/staff/products/?category={self.category.pk}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {product["id"] for product in response.data},
            {self.product.pk, descendant_product.pk, secondary_category_product.pk},
        )
        self.assertNotIn(outside_product.pk, {product["id"] for product in response.data})

    def test_staff_products_reject_non_numeric_category_filters(self):
        self.login_as_staff()

        response = self.client.get("/api/v1/staff/products/?category=invalid")

        self.assertEqual(response.status_code, 400)
        self.assertIn("category", response.data)

    def test_staff_product_catalog_uses_cache_and_invalidates_after_edit(self):
        self.login_as_staff()
        path = "/api/v1/staff/products/"

        first_response = self.client.get(path)

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(first_response.data[0]["price_ugx"], 5000)
        with patch(
            "core.staff_api_views.StaffProductListCreate.get_queryset",
            side_effect=AssertionError("Expected the cached product response."),
        ):
            cached_response = self.client.get(path)
        self.assertEqual(cached_response.status_code, 200)
        self.assertEqual(cached_response.data, first_response.data)

        with self.captureOnCommitCallbacks(execute=True):
            update_response = self.client.patch(
                f"{path}{self.product.pk}/",
                {"price_ugx": 8000},
                format="json",
            )
        self.assertEqual(update_response.status_code, 200)

        refreshed_response = self.client.get(path)
        self.assertEqual(refreshed_response.status_code, 200)
        self.assertEqual(refreshed_response.data[0]["price_ugx"], 8000)

    def test_staff_category_catalog_uses_cache_and_invalidates_after_edit(self):
        self.login_as_staff()
        path = "/api/v1/staff/categories/"

        first_response = self.client.get(path)

        self.assertEqual(first_response.status_code, 200)
        with patch(
            "core.staff_api_views.StaffCategoryListCreate.get_queryset",
            side_effect=AssertionError("Expected the cached category response."),
        ):
            cached_response = self.client.get(path)
        self.assertEqual(cached_response.status_code, 200)
        self.assertEqual(cached_response.data, first_response.data)

        with self.captureOnCommitCallbacks(execute=True):
            update_response = self.client.patch(
                f"{path}{self.category.pk}/",
                {"name": "Updated Drinks"},
                format="json",
            )
        self.assertEqual(update_response.status_code, 200, update_response.data)

        refreshed_response = self.client.get(path)
        self.assertEqual(refreshed_response.status_code, 200)
        refreshed_category = next(
            row for row in refreshed_response.data if row["id"] == self.category.pk
        )
        self.assertEqual(refreshed_category["name"], "Updated Drinks")

    def test_staff_pos_catalog_uses_cached_product_data(self):
        self.login_as_staff()
        path = "/api/v1/staff/pos/catalog/"

        first_response = self.client.get(path)

        self.assertEqual(first_response.status_code, 200)
        with patch(
            "core.pos_api_views.visible_category_ids",
            side_effect=AssertionError("Expected the cached POS catalog."),
        ):
            cached_response = self.client.get(path)
        self.assertEqual(cached_response.status_code, 200)
        self.assertEqual(cached_response.data, first_response.data)

    def test_pos_checkout_updates_the_matching_cash_account(self):
        cash_account = CashFinanceAccount.objects.create(
            name="POS cash",
            kind=CashFinanceAccount.AccountKind.CASH,
            finance_account=PurchasingSettings.objects.get(pk=1).cash_account,
        )
        self.login_as_staff()

        response = self.client.post(
            "/api/v1/staff/pos/checkout/",
            {
                "payment_method": Payment.Method.CASH,
                "items": [{"product": self.product.slug, "quantity": 2}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(
            cash_account.balance_ugx(),
            Decimal(str(self.product.price_ugx * 2)),
        )
        payment = Payment.objects.get(pk=response.data["payment"]["id"])
        self.assertTrue(
            CashFinanceTransaction.objects.filter(
                account=cash_account,
                idempotency_key=f"sale-payment:{payment.pk}",
                net_ugx=Decimal(str(payment.amount_ugx)),
            ).exists()
        )

    def test_staff_can_upload_product_image_for_public_menu(self):
        self.login_as_staff()
        with (
            override_settings(
                CLOUDINARY_NAME="demo",
                CLOUDINARY_KEY="test-key",
                CLOUDINARY_SECRET="test-secret",
            ),
            patch(
                "core.staff_api_serializers.cloudinary.uploader.upload",
                side_effect=lambda image, **options: {
                    "secure_url": (
                        "https://res.cloudinary.com/demo/image/upload/"
                        f"{options['public_id']}.webp"
                    ),
                    "public_id": options["public_id"],
                },
            ) as upload_image,
        ):
            response = self.client.post(
                "/api/v1/staff/products/",
                {
                    "name": "Uploaded Dish",
                    "category_id": self.category.id,
                    "description": "",
                    "price_ugx": 8000,
                    "image_url": "",
                    "image_file": SimpleUploadedFile(
                        "dish.webp", b"sample image", content_type="image/webp"
                    ),
                    "is_available": True,
                    "is_featured": False,
                    "sort_order": 0,
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(
            response.data["image_url"].startswith("https://res.cloudinary.com/")
        )
        upload_image.assert_called_once()
        public_id = upload_image.call_args.kwargs["public_id"]
        self.assertTrue(public_id.startswith("kalitusi/products/"))
        asset_uuid = public_id.rsplit("/", 1)[-1]
        self.assertEqual(str(uuid.UUID(asset_uuid)), asset_uuid)
        self.assertFalse(upload_image.call_args.kwargs["overwrite"])

        public_products = self.client.get("/api/v1/products/")
        uploaded_product = next(
            product
            for product in public_products.data
            if product["id"] == response.data["id"]
        )
        self.assertEqual(uploaded_product["image"], response.data["image_url"])

    def test_staff_can_upload_lodge_image_for_public_cottages(self):
        self.login_as_staff()
        with (
            override_settings(
                CLOUDINARY_NAME="demo",
                CLOUDINARY_KEY="test-key",
                CLOUDINARY_SECRET="test-secret",
            ),
            patch(
                "core.staff_api_serializers.cloudinary.uploader.upload",
                side_effect=lambda image, **options: {
                    "secure_url": (
                        f"https://res.cloudinary.com/demo/{options['public_id']}.webp"
                    ),
                    "public_id": options["public_id"],
                },
            ) as upload_image,
        ):
            response = self.client.patch(
                f"/api/v1/staff/lodges/{self.lodge.pk}/",
                {
                    "image_file": SimpleUploadedFile(
                        "cottage.webp", b"sample image", content_type="image/webp"
                    )
                },
                format="multipart",
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.data["image_url"].startswith("https://res.cloudinary.com/")
        )
        upload_image.assert_called_once()
        public_id = upload_image.call_args.kwargs["public_id"]
        self.assertTrue(public_id.startswith("kalitusi/lodges/"))
        asset_uuid = public_id.rsplit("/", 1)[-1]
        self.assertEqual(str(uuid.UUID(asset_uuid)), asset_uuid)
        self.assertFalse(upload_image.call_args.kwargs["overwrite"])

        public_lodges = self.client.get("/api/v1/lodges/")
        self.assertEqual(public_lodges.status_code, 200)
        self.assertEqual(public_lodges.data[0]["image_url"], response.data["image_url"])

    def test_staff_product_image_rejects_data_urls(self):
        self.login_as_staff()
        response = self.client.post(
            "/api/v1/staff/products/",
            {
                "name": "Invalid Image Dish",
                "category_id": self.category.id,
                "description": "",
                "price_ugx": 8000,
                "image_url": "data:text/html;base64,PGgxPk5vdCBhbiBpbWFnZTwvaDE+",
                "is_available": True,
                "is_featured": False,
                "sort_order": 0,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("image_url", response.data)

    def test_staff_product_image_rejects_oversized_uploads(self):
        self.login_as_staff()
        response = self.client.post(
            "/api/v1/staff/products/",
            {
                "name": "Oversized Image Dish",
                "category_id": self.category.id,
                "description": "",
                "price_ugx": 8000,
                "image_file": SimpleUploadedFile(
                    "large.webp",
                    b"x" * (10 * 1024 * 1024 + 1),
                    content_type="image/webp",
                ),
                "is_available": True,
                "is_featured": False,
                "sort_order": 0,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("image_file", response.data)

    def test_product_image_upload_requires_cloudinary_configuration(self):
        self.login_as_staff()
        with override_settings(
            CLOUDINARY_NAME="",
            CLOUDINARY_KEY="",
            CLOUDINARY_SECRET="",
        ):
            response = self.client.post(
                "/api/v1/staff/products/",
                {
                    "name": "Unconfigured Image Dish",
                    "category_id": self.category.id,
                    "description": "",
                    "price_ugx": 8000,
                    "image_file": SimpleUploadedFile(
                        "dish.webp", b"sample image", content_type="image/webp"
                    ),
                    "is_available": True,
                    "is_featured": False,
                    "sort_order": 0,
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("image_file", response.data)
        self.assertFalse(Product.objects.filter(name="Unconfigured Image Dish").exists())

    def test_staff_can_accept_orders_and_conflicting_reservations_cannot_be_confirmed(self):
        self.login_as_staff()
        order = Order.objects.create(
            guest_name="Order Guest",
            phone="+256700000000",
            order_type=Order.OrderType.DINE_IN,
            location="Table 2",
        )
        response = self.client.patch(
            f"/api/v1/staff/orders/{order.id}/",
            {"status": Order.Status.ACCEPTED},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.ACCEPTED)
        for next_status in (
            Order.Status.PREPARING,
            Order.Status.READY,
            Order.Status.COMPLETED,
        ):
            response = self.client.patch(
                f"/api/v1/staff/orders/{order.id}/",
                {"status": next_status},
                format="json",
            )
            self.assertEqual(response.status_code, 200)
            order.refresh_from_db()
            self.assertEqual(order.status, next_status)

        today = date.today()
        LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Confirmed Guest",
            phone="+256700000001",
            check_in=today + timedelta(days=4),
            check_out=today + timedelta(days=7),
            status=LodgeReservation.Status.CONFIRMED,
        )
        pending = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Pending Guest",
            phone="+256700000002",
            check_in=today + timedelta(days=6),
            check_out=today + timedelta(days=8),
        )
        response = self.client.patch(
            f"/api/v1/staff/reservations/{pending.id}/",
            {"status": LodgeReservation.Status.CONFIRMED},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        pending.refresh_from_db()
        self.assertEqual(pending.status, LodgeReservation.Status.PENDING)

    def test_staff_can_edit_reservation_details(self):
        self.login_as_staff()
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Original Guest",
            phone="+256700000001",
            check_in=date.today() + timedelta(days=8),
            check_out=date.today() + timedelta(days=10),
        )
        second_lodge = Lodge.objects.create(name="Garden Cottage", capacity=6)
        check_in = date.today() + timedelta(days=12)
        check_out = date.today() + timedelta(days=15)

        missing_rate = self.client.patch(
            f"/api/v1/staff/reservations/{reservation.id}/",
            {"status": LodgeReservation.Status.CONFIRMED},
            format="json",
        )
        self.assertEqual(missing_rate.status_code, 400)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, LodgeReservation.Status.PENDING)

        response = self.client.patch(
            f"/api/v1/staff/reservations/{reservation.id}/",
            {
                "lodge": second_lodge.id,
                "guest_name": "Updated Guest",
                "email": "guest@example.com",
                "phone": "+256700000099",
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 3,
                "children": 2,
                "note": "Ground-floor room requested",
                "status": LodgeReservation.Status.CONFIRMED,
                "nightly_rate_ugx": 50000,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["lodge"], second_lodge.id)
        self.assertEqual(response.data["lodge_name"], second_lodge.name)
        self.assertEqual(response.data["guest_name"], "Updated Guest")
        self.assertEqual(response.data["email"], "guest@example.com")
        self.assertEqual(response.data["phone"], "+256700000099")
        self.assertEqual(response.data["check_in"], check_in.isoformat())
        self.assertEqual(response.data["check_out"], check_out.isoformat())
        self.assertEqual(response.data["adults"], 3)
        self.assertEqual(response.data["children"], 2)
        self.assertEqual(response.data["note"], "Ground-floor room requested")
        self.assertEqual(response.data["status"], LodgeReservation.Status.CONFIRMED)
        self.assertEqual(response.data["nightly_rate_ugx"], 50000)
        self.assertEqual(response.data["total_due_ugx"], 150000)

    def test_confirmation_books_dates_and_cancellation_releases_them(self):
        self.login_as_staff()
        check_in = timezone.localdate() + timedelta(days=30)
        check_out = check_in + timedelta(days=2)
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Calendar Guest",
            phone="+256700000001",
            check_in=check_in,
            check_out=check_out,
        )
        availability_url = (
            f"/api/v1/lodges/{self.lodge.slug}/availability/"
        )
        availability_params = {
            "month": check_in.strftime("%Y-%m"),
            "nights": 2,
            "guests": 2,
        }

        pending_availability = self.client.get(
            availability_url, availability_params
        )
        self.assertEqual(pending_availability.status_code, 200)
        self.assertIn(
            check_in.isoformat(),
            pending_availability.data["available_dates"],
        )
        self.assertNotIn(
            check_in.isoformat(),
            pending_availability.data["booked_dates"],
        )

        reservation_url = f"/api/v1/staff/reservations/{reservation.pk}/"
        confirmed = self.client.patch(
            reservation_url,
            {
                "status": LodgeReservation.Status.CONFIRMED,
                "nightly_rate_ugx": 75000,
            },
            format="json",
        )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.data["total_due_ugx"], 150000)

        confirmed_availability = self.client.get(
            availability_url, availability_params
        )
        self.assertEqual(confirmed_availability.status_code, 200)
        self.assertIn(
            check_in.isoformat(),
            confirmed_availability.data["booked_dates"],
        )
        self.assertNotIn(
            check_in.isoformat(),
            confirmed_availability.data["available_dates"],
        )

        cancelled = self.client.patch(
            reservation_url,
            {
                "status": LodgeReservation.Status.CANCELLED,
                "cancellation_reason": "Operational circumstances",
            },
            format="json",
        )
        self.assertEqual(cancelled.status_code, 200)

        cancelled_availability = self.client.get(
            availability_url, availability_params
        )
        self.assertEqual(cancelled_availability.status_code, 200)
        self.assertIn(
            check_in.isoformat(),
            cancelled_availability.data["available_dates"],
        )
        self.assertNotIn(
            check_in.isoformat(),
            cancelled_availability.data["booked_dates"],
        )

    def test_checked_in_stays_allow_past_arrival_and_block_overlaps(self):
        self.login_as_staff()
        today = date.today()
        checked_in = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="In-house Guest",
            phone="+256700000001",
            check_in=today - timedelta(days=1),
            check_out=today + timedelta(days=4),
            status=LodgeReservation.Status.CONFIRMED,
        )

        response = self.client.patch(
            f"/api/v1/staff/reservations/{checked_in.id}/",
            {"status": LodgeReservation.Status.CHECKED_IN},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], LodgeReservation.Status.CHECKED_IN)

        pending = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Next Guest",
            phone="+256700000002",
            check_in=today + timedelta(days=1),
            check_out=today + timedelta(days=2),
        )
        response = self.client.patch(
            f"/api/v1/staff/reservations/{pending.id}/",
            {"status": LodgeReservation.Status.CONFIRMED},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        pending.refresh_from_db()
        self.assertEqual(pending.status, LodgeReservation.Status.PENDING)

        response = self.client.delete(
            f"/api/v1/staff/reservations/{checked_in.id}/"
        )
        self.assertEqual(response.status_code, 400)

    def test_staff_reservation_edits_validate_dates_and_lodge_capacity(self):
        self.login_as_staff()
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Guest",
            phone="+256700000001",
            check_in=date.today() + timedelta(days=8),
            check_out=date.today() + timedelta(days=10),
        )
        url = f"/api/v1/staff/reservations/{reservation.id}/"

        response = self.client.patch(
            url,
            {"adults": 4, "children": 1},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("adults", response.data)

        response = self.client.patch(
            url,
            {
                "check_in": (date.today() + timedelta(days=10)).isoformat(),
                "check_out": (date.today() + timedelta(days=9)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("check_out", response.data)

    def test_staff_can_manage_categories_and_lodges(self):
        self.login_as_staff()
        category_response = self.client.post(
            "/api/v1/staff/categories/",
            {"name": "Breakfast", "description": "Morning menu", "sort_order": 1},
            format="json",
        )
        self.assertEqual(category_response.status_code, 201)

        lodge_response = self.client.post(
            "/api/v1/staff/lodges/",
            {
                "name": "Forest Cabin",
                "description": "Quiet cabin",
                "capacity": 3,
                "image_url": "",
                "is_active": True,
            },
            format="json",
        )
        self.assertEqual(lodge_response.status_code, 201)

    def test_staff_can_create_filter_calendar_and_delete_reservations(self):
        self.login_as_staff()
        check_in = date.today() + timedelta(days=14)
        check_out = check_in + timedelta(days=2)
        response = self.client.post(
            "/api/v1/staff/reservations/",
            {
                "lodge": self.lodge.id,
                "guest_name": "Walk-in Guest",
                "email": "walkin@example.com",
                "phone": "+256700000008",
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "children": 0,
                "occasion": "Anniversary",
                "source": LodgeReservation.Source.WALK_IN,
                "status": LodgeReservation.Status.PENDING,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        reservation_id = response.data["id"]
        self.assertEqual(response.data["source"], LodgeReservation.Source.WALK_IN)
        self.assertEqual(response.data["occasion"], "Anniversary")

        listing = self.client.get(
            "/api/v1/staff/reservations/",
            {"q": "Walk-in", "source": LodgeReservation.Source.WALK_IN},
        )
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.data["count"], 1)
        self.assertEqual(listing.data["results"][0]["id"], reservation_id)

        calendar = self.client.get(
            "/api/v1/staff/reservations/calendar/",
            {"start": check_in.isoformat(), "end": check_out.isoformat()},
        )
        self.assertEqual(calendar.status_code, 200)
        self.assertEqual(calendar.data[0]["id"], reservation_id)

        response = self.client.patch(
            f"/api/v1/staff/reservations/{reservation_id}/",
            {
                "status": LodgeReservation.Status.CANCELLED,
                "cancellation_reason": "Guest asked to cancel.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.delete(f"/api/v1/staff/reservations/{reservation_id}/")
        self.assertEqual(response.status_code, 204)

    def test_only_superusers_can_delete_paid_reservations_and_related_records(self):
        self.login_as_staff()
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Paid Guest",
            phone="+256700000009",
            check_in=date.today() + timedelta(days=14),
            check_out=date.today() + timedelta(days=16),
            status=LodgeReservation.Status.CANCELLED,
        )
        payment = Payment.objects.create(
            reservation=reservation,
            amount_ugx=50000,
            method=Payment.Method.CASH,
            transaction_reference="RESERVATION-DELETE-PROTECTED-001",
            verified_by=self.staff,
        )
        receipt = PaymentReceipt.objects.create(
            payment=payment,
            number="RESERVATION-DELETE-PROTECTED-RECEIPT",
            verification_token_digest="a" * 64,
            total_due_ugx=50000,
            paid_to_date_ugx=50000,
            balance_ugx=0,
            pdf_data=b"test-pdf",
        )
        document = SalesDocument.objects.create(
            category=SalesDocument.Category.COTTAGE,
            document_date=date.today(),
            payment_method=Payment.Method.CASH,
            amount_paid_ugx=50000,
            total_ugx=50000,
            reservation=reservation,
        )

        response = self.client.delete(
            f"/api/v1/staff/reservations/{reservation.id}/"
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(LodgeReservation.objects.filter(pk=reservation.pk).exists())
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())
        self.assertTrue(PaymentReceipt.objects.filter(pk=receipt.pk).exists())
        self.assertTrue(SalesDocument.objects.filter(pk=document.pk).exists())

        superuser = get_user_model().objects.create_superuser(
            username="reservation-superuser",
            email="superuser@example.com",
            password="superuser-password",
        )
        self.client.force_authenticate(user=superuser)
        response = self.client.delete(
            f"/api/v1/staff/reservations/{reservation.id}/"
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(LodgeReservation.objects.filter(pk=reservation.pk).exists())
        self.assertFalse(Payment.objects.filter(pk=payment.pk).exists())
        self.assertFalse(PaymentReceipt.objects.filter(pk=receipt.pk).exists())
        self.assertFalse(SalesDocument.objects.filter(pk=document.pk).exists())

    def test_staff_can_manage_blockouts_and_blockouts_reject_active_stays(self):
        self.login_as_staff()
        start = date.today() + timedelta(days=20)
        end = start + timedelta(days=2)
        response = self.client.post(
            "/api/v1/staff/lodge-blockouts/",
            {
                "lodge": self.lodge.id,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "reason": "Maintenance",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        blockout_id = response.data["id"]
        unavailable = self.client.get(
            "/api/v1/lodges/",
            {
                "check_in": start.isoformat(),
                "check_out": end.isoformat(),
                "guests": 2,
            },
        )
        self.assertEqual(unavailable.status_code, 200)
        self.assertEqual(unavailable.data, [])

        active_check_in = date.today() + timedelta(days=30)
        active_reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Active Guest",
            phone="+256700000001",
            check_in=active_check_in,
            check_out=active_check_in + timedelta(days=2),
            status=LodgeReservation.Status.CONFIRMED,
        )
        response = self.client.post(
            "/api/v1/staff/lodge-blockouts/",
            {
                "lodge": self.lodge.id,
                "start_date": active_reservation.check_in.isoformat(),
                "end_date": active_reservation.check_out.isoformat(),
                "reason": "Closed",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        in_house_start = date.today() - timedelta(days=1)
        LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="In-house Guest",
            phone="+256700000002",
            check_in=in_house_start,
            check_out=in_house_start + timedelta(days=3),
            status=LodgeReservation.Status.CHECKED_IN,
        )
        response = self.client.post(
            "/api/v1/staff/lodge-blockouts/",
            {
                "lodge": self.lodge.id,
                "start_date": date.today().isoformat(),
                "end_date": (date.today() + timedelta(days=1)).isoformat(),
                "reason": "Maintenance",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.client.delete(f"/api/v1/staff/lodge-blockouts/{blockout_id}/")


@override_settings(RESEND_API_KEY="", EMAIL_HOST="", DEFAULT_FROM_EMAIL="")
class StaffSalesDocumentApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user(
            username="sales-admin",
            password="staff-password",
            is_staff=True,
        )
        self.staff.groups.add(Group.objects.get(name="Admin"))
        self.category = Category.objects.create(name="Sales drinks")
        self.product = Product.objects.create(
            name="Soda bottle",
            category=self.category,
            price_ugx=20000,
        )
        self.lodge = Lodge.objects.create(name="Lake Cottage")

    def login_as_staff(self):
        self.client.force_authenticate(user=self.staff)

    def payload(self, **overrides):
        data = {
            "document_type": "invoice",
            "customer_name": "A Guest",
            "customer_email": "guest@example.com",
            "customer_phone": "+256700000010",
            "service": "Walk-in sale",
            "location": "Fort Portal",
            "document_date": date.today().isoformat(),
            "payment_method": "cash",
            "amount_paid_ugx": 0,
            "items": [
                {
                    "product_id": self.product.id,
                    "description": "Soda bottle",
                    "quantity": 2,
                    "unit_cost_ugx": 20000,
                }
            ],
        }
        data.update(overrides)
        return data

    def test_others_invoice_requires_booking_dates(self):
        self.login_as_staff()

        response = self.client.post(
            "/api/v1/staff/invoices/others/",
            self.payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("end_date", response.data)

    def test_others_accepts_dates_from_booking_details(self):
        self.login_as_staff()
        arrival = date.today() + timedelta(days=7)
        departure = arrival + timedelta(days=3)

        response = self.client.post(
            "/api/v1/staff/invoices/others/",
            self.payload(
                document_type="receipt",
                amount_paid_ugx=40000,
                booking_details={
                    "arrival_date": arrival.isoformat(),
                    "departure_date": departure.isoformat(),
                },
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["start_date"], arrival.isoformat())
        self.assertEqual(response.data["end_date"], departure.isoformat())

    def test_others_saves_vehicle_and_responsible_person_details_and_charge_mode(self):
        self.login_as_staff()
        arrival = date.today() + timedelta(days=7)
        departure = arrival + timedelta(days=2)
        responsible_person = get_user_model().objects.create_user(
            username="camping-lead",
            first_name="Camping",
            last_name="Lead",
            is_staff=True,
        )

        response = self.client.post(
            "/api/v1/staff/invoices/others/",
            self.payload(
                start_date=arrival.isoformat(),
                end_date=departure.isoformat(),
                booking_details={
                    "number_of_people": "3",
                    "responsible_person_id": responsible_person.pk,
                    "vehicles": [
                        {
                            "registration_number": "UAA 123A",
                            "has_rooftop_tent": True,
                            "rooftop_tents": 1,
                        }
                    ],
                },
                items=[
                    {
                        "description": "Camping site",
                        "quantity": 2,
                        "unit_cost_ugx": 50000,
                        "charge_mode": "days_nights",
                    }
                ],
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        document = SalesDocument.objects.get(pk=response.data["id"])
        self.assertEqual(
            document.booking_details["responsible_person_name"],
            "Camping Lead",
        )
        self.assertEqual(
            document.booking_details["vehicles"][0]["registration_number"],
            "UAA 123A",
        )
        self.assertEqual(response.data["items"][0]["charge_mode"], "days_nights")

    def test_others_rejects_invalid_rooftop_tent_count(self):
        self.login_as_staff()
        arrival = date.today() + timedelta(days=7)
        departure = arrival + timedelta(days=2)

        response = self.client.post(
            "/api/v1/staff/invoices/others/",
            self.payload(
                start_date=arrival.isoformat(),
                end_date=departure.isoformat(),
                booking_details={
                    "vehicles": [
                        {
                            "registration_number": "UAA 123A",
                            "has_rooftop_tent": True,
                            "rooftop_tents": "one",
                        }
                    ],
                },
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("booking_details", response.data)

    def test_staff_can_fetch_names_for_responsible_person_selector(self):
        self.login_as_staff()
        person = get_user_model().objects.create_user(
            username="activity-lead",
            first_name="Activity",
            last_name="Lead",
            is_staff=True,
        )

        response = self.client.get(
            "/api/v1/staff/invoices/others/responsible-people/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            {"id": person.pk, "name": "Activity Lead"},
            response.data,
        )

    @override_settings(RESEND_API_KEY="test-resend-key", DEFAULT_FROM_EMAIL="")
    def test_others_invoice_creation_sends_booking_confirmation(self):
        self.login_as_staff()

        with (
            patch("core.email_notifications._send_with_resend_api", return_value=True) as send_email,
            patch("core.sales_document_emails._invoice_pdf", return_value=b"%PDF-1.4 test"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            created = self.client.post(
                "/api/v1/staff/invoices/others/",
                self.payload(
                    service="4x4 rooftop tent camping",
                    start_date=(date.today() + timedelta(days=7)).isoformat(),
                    end_date=(date.today() + timedelta(days=10)).isoformat(),
                    booking_details={
                        "service_category": "Camping",
                        "number_of_people": "4",
                        "vehicles": "2",
                        "rooftop_tents": "2",
                    },
                    items=[
                        {
                            "description": "4x4 rooftop tent camping",
                            "quantity": 2,
                            "unit_cost_ugx": 180000,
                        }
                    ],
                ),
                format="json",
            )

        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["invoice_email_status"], "sent")
        self.assertEqual(
            created.data["start_date"],
            (date.today() + timedelta(days=7)).isoformat(),
        )
        self.assertEqual(
            created.data["end_date"],
            (date.today() + timedelta(days=10)).isoformat(),
        )
        self.assertEqual(send_email.call_args.kwargs["from_email"], "Kalitusi Management <info@kalitusi.com>")
        self.assertEqual(
            send_email.call_args.args[1].splitlines()[0],
            "Dear A Guest,",
        )
        self.assertIn("Booking Reference:", send_email.call_args.args[1])
        self.assertIn("Service: 4x4 rooftop tent camping", send_email.call_args.args[1])
        self.assertIn("Guests: 4", send_email.call_args.args[1])
        self.assertIn("- Total Amount: UGX 360,000", send_email.call_args.args[1])
        self.assertIn("Absa Bank Transfer, Cash or Card", send_email.call_args.args[1])
        self.assertIn("Experience Nature. Enjoy Comfort. Create Memories.", send_email.call_args.args[1])
        self.assertIn("<strong>Booking Reference:</strong>", send_email.call_args.kwargs["html_message"])
        from .sales_document_emails import _invoice_pdf

        document = SalesDocument.objects.get(pk=created.data["id"])
        with patch("core.sales_document_emails.build_document_pdf", return_value=b"%PDF test") as build_pdf:
            _invoice_pdf(document)
        self.assertTrue(build_pdf.call_args.kwargs["show_booking_dates"])
        self.assertEqual(build_pdf.call_args.kwargs["arrival_date"], document.start_date)
        self.assertEqual(build_pdf.call_args.kwargs["departure_date"], document.end_date)

    def test_staff_can_create_and_list_menu_invoice_with_calculated_line_totals(self):
        self.login_as_staff()

        created = self.client.post(
            "/api/v1/staff/invoices/menu/",
            self.payload(company_name="Green Valley Produce Ltd"),
            format="json",
        )

        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.data["category"], SalesDocument.Category.MENU)
        self.assertEqual(created.data["company_name"], "Green Valley Produce Ltd")
        self.assertEqual(created.data["total_ugx"], 40000)
        self.assertEqual(created.data["items"][0]["line_total_ugx"], 40000)
        self.assertEqual(created.data["items"][0]["quantity"], 2)
        self.assertEqual(created.data["items"][0]["unit_cost_ugx"], 20000)

        listed = self.client.get("/api/v1/staff/invoices/menu/")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data["count"], 1)
        self.assertEqual(listed.data["results"][0]["number"], created.data["number"])
        self.assertEqual(
            listed.data["results"][0]["company_name"], "Green Valley Produce Ltd"
        )

    def test_paid_sales_receipt_increases_the_matching_cash_account(self):
        cash_account = CashFinanceAccount.objects.create(
            name="Invoice receipt cash",
            kind=CashFinanceAccount.AccountKind.CASH,
            finance_account=PurchasingSettings.objects.get(pk=1).cash_account,
        )
        self.login_as_staff()

        created = self.client.post(
            "/api/v1/staff/invoices/menu/",
            self.payload(document_type="receipt", amount_paid_ugx=40000),
            format="json",
        )

        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(cash_account.balance_ugx(), Decimal("40000.00"))
        self.assertTrue(
            CashFinanceTransaction.objects.filter(
                account=cash_account,
                idempotency_key=f"sales-document:{created.data['id']}",
                net_ugx=Decimal("40000.00"),
            ).exists()
        )

    def test_empty_invoice_is_saved_as_zero_value_and_receipts_still_need_items(self):
        self.login_as_staff()
        empty_invoice_payload = self.payload()
        empty_invoice_payload.pop("items")

        created = self.client.post(
            "/api/v1/staff/invoices/menu/",
            empty_invoice_payload,
            format="json",
        )

        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["total_ugx"], 0)
        self.assertEqual(created.data["balance_ugx"], 0)
        self.assertEqual(created.data["items"], [])
        self.assertEqual(
            SalesDocument.objects.get(pk=created.data["id"]).total_ugx,
            0,
        )
        ledger = self.client.get("/api/v1/staff/invoices/menu/")
        self.assertEqual(ledger.data["count"], 1)
        self.assertEqual(ledger.data["results"][0]["total_ugx"], 0)

        empty_receipt = self.client.post(
            "/api/v1/staff/invoices/menu/",
            self.payload(document_type="receipt", items=[]),
            format="json",
        )
        self.assertEqual(empty_receipt.status_code, 400)
        self.assertIn("items", empty_receipt.data)

    def test_staff_can_permanently_delete_invoice_and_line_items(self):
        self.login_as_staff()
        created = self.client.post(
            "/api/v1/staff/invoices/menu/",
            self.payload(),
            format="json",
        )
        document_id = created.data["id"]
        line_id = created.data["items"][0]["id"]

        wrong_category = self.client.delete(
            f"/api/v1/staff/invoices/cottages/{document_id}/"
        )
        self.assertEqual(wrong_category.status_code, 404)
        self.assertTrue(SalesDocument.objects.filter(pk=document_id).exists())

        deleted = self.client.delete(
            f"/api/v1/staff/invoices/menu/{document_id}/"
        )

        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(SalesDocument.objects.filter(pk=document_id).exists())
        self.assertFalse(SalesDocumentLine.objects.filter(pk=line_id).exists())
        self.assertEqual(self.client.get("/api/v1/staff/invoices/menu/").data["count"], 0)

        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Reservation Guest",
            phone="+256700000020",
            check_in=date.today() + timedelta(days=5),
            check_out=date.today() + timedelta(days=6),
        )
        reservation_payment = Payment.objects.create(
            reservation=reservation,
            amount_ugx=60000,
            method=Payment.Method.CASH,
            transaction_reference="INVOICE-DELETE-RESERVATION-PAYMENT",
            verified_by=self.staff,
        )
        reservation_receipt = PaymentReceipt.objects.create(
            payment=reservation_payment,
            number="INVOICE-DELETE-RESERVATION-RECEIPT",
            verification_token_digest="f" * 64,
            total_due_ugx=60000,
            paid_to_date_ugx=60000,
            balance_ugx=0,
            pdf_data=b"test-pdf",
        )
        reservation_review = CustomerReview.objects.create(
            lodge=self.lodge,
            reservation=reservation,
            reviewer_name="Reservation Guest",
            rating=5,
            comment="Remove with reservation",
        )
        reservation_read = StaffReservationRead.objects.create(
            user=self.staff,
            reservation=reservation,
        )
        cottage_document = SalesDocument.objects.create(
            category=SalesDocument.Category.COTTAGE,
            document_type=SalesDocument.DocumentType.INVOICE,
            customer_name=reservation.guest_name,
            document_date=date.today(),
            payment_method=Payment.Method.CASH,
            total_ugx=60000,
            subtotal_ugx=60000,
            lodge=self.lodge,
            reservation=reservation,
        )
        cottage_line = SalesDocumentLine.objects.create(
            document=cottage_document,
            description="Lake Cottage accommodation",
            quantity=1,
            unit_cost_ugx=60000,
            line_total_ugx=60000,
        )

        cottage_deleted = self.client.delete(
            f"/api/v1/staff/invoices/cottages/{cottage_document.pk}/"
        )

        self.assertEqual(cottage_deleted.status_code, 204)
        self.assertFalse(LodgeReservation.objects.filter(pk=reservation.pk).exists())
        self.assertFalse(SalesDocumentLine.objects.filter(pk=cottage_line.pk).exists())
        self.assertFalse(Payment.objects.filter(pk=reservation_payment.pk).exists())
        self.assertFalse(PaymentReceipt.objects.filter(pk=reservation_receipt.pk).exists())
        self.assertFalse(CustomerReview.objects.filter(pk=reservation_review.pk).exists())
        self.assertFalse(StaffReservationRead.objects.filter(pk=reservation_read.pk).exists())

    def test_deleting_external_order_invoice_removes_linked_records_and_reverses_journals(self):
        from purchasing.models import (
            ExternalOrderActivity,
            ExternalOrderDelivery,
            ExternalOrderDeliveryLine,
            ExternalOrderIngredient,
        )

        self.login_as_staff()
        order = Order.objects.create(
            guest_name="Business Guest",
            phone="+256700000030",
            order_type=Order.OrderType.EXTERNAL_BUSINESS,
            location="External delivery",
            business_name="Test Business",
            status=Order.Status.PREPARING,
            total_ugx=40000,
        )
        order_item = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=40000,
            quantity=1,
            line_total_ugx=40000,
        )
        payment = Payment.objects.create(
            order=order,
            amount_ugx=10000,
            method=Payment.Method.CASH,
            transaction_reference="INVOICE-DELETE-ORDER-PAYMENT",
            verified_by=self.staff,
        )
        receipt = PaymentReceipt.objects.create(
            payment=payment,
            number="INVOICE-DELETE-ORDER-RECEIPT",
            verification_token_digest="a" * 64,
            total_due_ugx=40000,
            paid_to_date_ugx=10000,
            balance_ugx=30000,
            pdf_data=b"test-pdf",
        )
        review = CustomerReview.objects.create(
            product=self.product,
            order=order,
            reviewer_name="Business Guest",
            rating=5,
            comment="Remove with order",
        )
        document = SalesDocument.objects.create(
            category=SalesDocument.Category.MENU,
            document_date=date.today(),
            payment_method=Payment.Method.CASH,
            total_ugx=40000,
            external_order=order,
        )
        line = SalesDocumentLine.objects.create(
            document=document,
            description="External order",
            quantity=1,
            unit_cost_ugx=40000,
            line_total_ugx=40000,
        )
        stock_item = PurchasingItem.objects.create(
            name="Invoice deletion ingredient",
            sku="INVOICE-DELETE-INGREDIENT",
            category="Test",
        )
        location = InventoryLocation.objects.create(
            name="Invoice deletion kitchen",
            code="INV-DELETE",
        )
        inventory_account = FinanceAccount.objects.create(
            code="INV-DELETE",
            name="Invoice deletion inventory",
            account_type=FinanceAccount.AccountType.ASSET,
        )
        purchasing_settings, _ = PurchasingSettings.objects.get_or_create(pk=1)
        purchasing_settings.inventory_account = inventory_account
        purchasing_settings.grni_account = inventory_account
        purchasing_settings.payable_account = inventory_account
        purchasing_settings.cash_account = inventory_account
        purchasing_settings.bank_account = inventory_account
        purchasing_settings.expense_account = inventory_account
        purchasing_settings.tax_asset_account = inventory_account
        purchasing_settings.save()
        from purchasing.services import post_inventory_movement

        post_inventory_movement(
            item=stock_item,
            location=location,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=2,
            unit_cost_ugx=100,
            actor=self.staff,
            source_type="test",
            source_id="invoice-delete-opening",
        )
        stock_movement = post_inventory_movement(
            item=stock_item,
            location=location,
            movement_type=InventoryStockMovement.MovementType.SALES,
            quantity_out=1,
            unit_cost_ugx=100,
            actor=self.staff,
            source_type="external_order",
            source_id=str(order.pk),
            consumed_product=self.product,
        )
        ingredient = ExternalOrderIngredient.objects.create(
            order=order,
            order_item=order_item,
            item=stock_item,
            location=location,
            required_quantity=1,
            movement=stock_movement,
        )
        delivery = ExternalOrderDelivery.objects.create(
            order=order,
            delivery_person="Test Driver",
            created_by=self.staff,
        )
        delivery_line = ExternalOrderDeliveryLine.objects.create(
            delivery=delivery,
            order_item=order_item,
            quantity=1,
        )
        activity = ExternalOrderActivity.objects.create(
            order=order,
            action="created",
            actor=self.staff,
        )
        stock_deduction = StockDeduction.objects.create(
            order=order,
            status_at_deduction=Order.Status.COMPLETED,
        )
        account = FinanceAccount.objects.create(
            code="INVOICE-AR",
            name="Invoice deletion receivable",
            account_type=FinanceAccount.AccountType.ASSET,
        )
        revenue = FinanceAccount.objects.create(
            code="INVOICE-REV",
            name="Invoice deletion revenue",
            account_type=FinanceAccount.AccountType.INCOME,
        )
        sale_entry = JournalEntry.objects.create(
            source_type="external_order_sale",
            source_id=order.pk,
            entry_date=date.today(),
            memo="External sale",
            created_by=self.staff,
        )
        JournalLine.objects.create(
            entry=sale_entry,
            account=account,
            debit_ugx=40000,
            description="Receivable",
        )
        JournalLine.objects.create(
            entry=sale_entry,
            account=revenue,
            credit_ugx=40000,
            description="Revenue",
        )
        payment_entry = JournalEntry.objects.create(
            source_type="external_order_payment",
            source_id=payment.pk,
            entry_date=date.today(),
            memo="External payment",
            created_by=self.staff,
        )
        JournalLine.objects.create(
            entry=payment_entry,
            account=account,
            debit_ugx=10000,
            description="Cash",
        )
        JournalLine.objects.create(
            entry=payment_entry,
            account=revenue,
            credit_ugx=10000,
            description="Receivable settlement",
        )
        cogs_entry = JournalEntry.objects.create(
            source_type="external_order_cogs",
            source_id=order.pk,
            entry_date=date.today(),
            memo="External order COGS",
            created_by=self.staff,
        )
        JournalLine.objects.create(
            entry=cogs_entry,
            account=inventory_account,
            debit_ugx=100,
            description="COGS",
        )
        JournalLine.objects.create(
            entry=cogs_entry,
            account=inventory_account,
            credit_ugx=100,
            description="Inventory",
        )

        response = self.client.delete(
            f"/api/v1/staff/invoices/menu/{document.pk}/"
        )

        self.assertEqual(response.status_code, 204, response.data)
        for model, record in (
            (Order, order),
            (Payment, payment),
            (PaymentReceipt, receipt),
            (CustomerReview, review),
            (SalesDocument, document),
            (SalesDocumentLine, line),
            (OrderItem, order_item),
            (ExternalOrderIngredient, ingredient),
            (ExternalOrderDelivery, delivery),
            (ExternalOrderDeliveryLine, delivery_line),
            (ExternalOrderActivity, activity),
            (StockDeduction, stock_deduction),
        ):
            self.assertFalse(model.objects.filter(pk=record.pk).exists())
        reversals = JournalEntry.objects.filter(
            source_type="sales_document_deletion",
            reversal_of__in=(sale_entry, payment_entry),
        )
        self.assertEqual(reversals.count(), 2)
        self.assertEqual(
            sum((line.debit_ugx for entry in reversals for line in entry.lines.all()), 0),
            50000,
        )
        self.assertEqual(
            sum((line.credit_ugx for entry in reversals for line in entry.lines.all()), 0),
            50000,
        )
        self.assertFalse(JournalEntry.objects.filter(reversal_of=cogs_entry).exists())
        self.assertEqual(
            InventoryStockBalance.objects.get(
                item=stock_item,
                location=location,
            ).quantity_on_hand,
            1,
        )
        self.assertEqual(
            InventoryStockMovement.objects.filter(
                source_type="external_order_deletion",
                source_id=str(order.pk),
            ).count(),
            2,
        )

    def test_cottage_ledger_records_manual_and_reservation_documents_separately(self):
        self.login_as_staff()
        check_in = date.today() + timedelta(days=7)
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Reservation Guest",
            email="stay@example.com",
            phone="+256700000020",
            check_in=check_in,
            check_out=check_in + timedelta(days=2),
            total_due_ugx=120000,
        )

        with (
            patch("core.sales_document_emails._send_email", return_value=True) as send_email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            reserved = self.client.post(
                "/api/v1/staff/invoices/cottages/",
                self.payload(
                    reservation_id=reservation.id,
                    customer_email="billing@example.com",
                    due_date=(check_in - timedelta(days=1)).isoformat(),
                    items=[
                        {
                            "description": "Lake Cottage stay",
                            "quantity": 1,
                            "unit_cost_ugx": 120000,
                        }
                    ],
                ),
                format="json",
            )
        manual = self.client.post(
            "/api/v1/staff/invoices/cottages/",
            self.payload(
                lodge_id=self.lodge.id,
                start_date=check_in.isoformat(),
                end_date=(check_in + timedelta(days=1)).isoformat(),
                items=[
                    {
                        "description": "Lake Cottage night",
                        "quantity": 1,
                        "unit_cost_ugx": 85000,
                    }
                ],
            ),
            format="json",
        )

        self.assertEqual(reserved.status_code, 201)
        self.assertEqual(reserved.data["customer_name"], "Reservation Guest")
        self.assertEqual(reserved.data["document_date"], check_in.isoformat())
        self.assertEqual(reserved.data["due_date"], (check_in - timedelta(days=1)).isoformat())
        self.assertEqual(reserved.data["lodge_name"], "Lake Cottage")
        self.assertEqual(send_email.call_count, 1)
        self.assertEqual(send_email.call_args.args[2], ["billing@example.com"])
        self.assertEqual(
            reserved.data["invoice_email_status"],
            SalesDocument.InvoiceEmailStatus.SENT,
        )
        self.assertEqual(
            send_email.call_args.args[0],
            "Your Reservation Invoice | Kalitusi Nature Resort",
        )
        self.assertIn(
            f"Invoice Number | {reserved.data['number']}",
            send_email.call_args.args[1],
        )
        self.assertIn("Duration | 2 Nights", send_email.call_args.args[1])
        self.assertIn("Number of Guests | 1", send_email.call_args.args[1])
        self.assertIn("Lake Cottage stay", send_email.call_args.args[1])
        self.assertIn("Total Invoice Amount: UGX 120,000", send_email.call_args.args[1])
        self.assertIn("Amount Paid: UGX 0", send_email.call_args.args[1])
        self.assertIn("Outstanding Balance: UGX 120,000", send_email.call_args.args[1])
        self.assertIn("Payment Due Date:", send_email.call_args.args[1])
        self.assertIn("Airtel Pay: 4396292", send_email.call_args.args[1])
        self.assertIn("Bank | Absa Bank", send_email.call_args.args[1])
        self.assertIn("Account Number | 6010343540", send_email.call_args.args[1])
        self.assertIn("Email: info@kalitusi.com", send_email.call_args.args[1])
        self.assertIn(
            "0200907407 / 0393101675",
            send_email.call_args.kwargs["html_message"],
        )
        self.assertIn("ITEMIZED CHARGES", send_email.call_args.kwargs["html_message"])
        self.assertIn("info@kalitusi.com", send_email.call_args.kwargs["html_message"])
        self.assertEqual(
            send_email.call_args.kwargs["from_name"],
            "Kalitusi Management",
        )
        attachment = send_email.call_args.kwargs["attachments"][0]
        self.assertEqual(
            attachment[0],
            f"Kalitusi-Invoice-{reserved.data['number']}.pdf",
        )
        self.assertEqual(attachment[2], "application/pdf")
        self.assertTrue(attachment[1].startswith(b"%PDF"))
        for payment_detail in (
            b"AIRTEL PAY 4396292",
            b"MOMO 571554",
            b"TEL. 0200907407 / 0393101675",
            b"BANK: Absa Bank",
            b"ACCOUNT NAME: Kalitusi Nature Resort LTD",
            b"ACCOUNT NUMBER: 6010343540",
        ):
            self.assertIn(payment_detail, attachment[1])
        stored_invoice = SalesDocument.objects.get(pk=reserved.data["id"])
        self.assertEqual(
            stored_invoice.invoice_email_status,
            SalesDocument.InvoiceEmailStatus.SENT,
        )
        self.assertEqual(stored_invoice.invoice_email_recipient, "billing@example.com")
        self.assertIsNotNone(stored_invoice.invoice_email_sent_at)
        self.assertEqual(manual.status_code, 201)
        self.assertEqual(manual.data["company_name"], "")
        self.assertEqual(manual.data["total_ugx"], 85000)
        self.assertEqual(
            manual.data["invoice_email_status"],
            SalesDocument.InvoiceEmailStatus.FAILED,
        )
        receipt = self.client.post(
            "/api/v1/staff/invoices/cottages/",
            self.payload(
                reservation_id=reservation.id,
                document_type="receipt",
                amount_paid_ugx=120000,
                items=[
                    {
                        "description": "Lake Cottage stay",
                        "quantity": 1,
                        "unit_cost_ugx": 120000,
                    }
                ],
            ),
            format="json",
        )
        self.assertEqual(receipt.status_code, 201)
        self.assertEqual(receipt.data["invoice_email_status"], "")
        self.assertEqual(send_email.call_count, 1)

        cottage_ledger = self.client.get("/api/v1/staff/invoices/cottages/")
        menu_ledger = self.client.get("/api/v1/staff/invoices/menu/")
        self.assertEqual(cottage_ledger.data["count"], 3)
        self.assertTrue(
            all(item["category"] == SalesDocument.Category.COTTAGE
                for item in cottage_ledger.data["results"])
        )
        self.assertEqual(menu_ledger.data["count"], 0)

    def test_walk_in_cottage_invoice_sends_email_and_supports_resend(self):
        self.login_as_staff()
        check_in = date.today() + timedelta(days=7)

        with (
            patch("core.sales_document_emails._send_email", return_value=True) as send_email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            created = self.client.post(
                "/api/v1/staff/invoices/cottages/",
                self.payload(
                    customer_email="walkin@example.com",
                    lodge_id=self.lodge.id,
                    start_date=check_in.isoformat(),
                    end_date=(check_in + timedelta(days=2)).isoformat(),
                    items=[
                        {
                            "description": "Lake Cottage stay",
                            "quantity": 1,
                            "unit_cost_ugx": 120000,
                        }
                    ],
                ),
                format="json",
            )

        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(send_email.call_count, 1)
        self.assertEqual(send_email.call_args.args[2], ["walkin@example.com"])
        self.assertIn("Number of Guests | Not specified", send_email.call_args.args[1])
        document = SalesDocument.objects.get(pk=created.data["id"])
        self.assertEqual(
            document.invoice_email_status,
            SalesDocument.InvoiceEmailStatus.SENT,
        )

        listed = self.client.get("/api/v1/staff/invoices/cottages/")
        self.assertEqual(listed.data["results"][0]["invoice_email_status"], "sent")

        with (
            patch("core.sales_document_emails._send_email", return_value=True) as resend_email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            resent = self.client.post(
                f"/api/v1/staff/invoices/cottages/{document.pk}/resend-email/",
                {},
                format="json",
            )
        self.assertEqual(resent.status_code, 200, resent.data)
        self.assertEqual(resend_email.call_count, 1)

    def test_failed_cottage_invoice_email_can_be_resent_by_invoice_staff(self):
        self.login_as_staff()
        check_in = date.today() + timedelta(days=7)
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Reservation Guest",
            email="stay@example.com",
            phone="+256700000020",
            check_in=check_in,
            check_out=check_in + timedelta(days=2),
            adults=2,
            children=1,
        )
        with (
            patch("core.sales_document_emails._send_email", return_value=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            created = self.client.post(
                "/api/v1/staff/invoices/cottages/",
                self.payload(
                    reservation_id=reservation.id,
                    customer_email="",
                    items=[
                        {
                            "description": "Lake Cottage stay",
                            "quantity": 1,
                            "unit_cost_ugx": 120000,
                        }
                    ],
                ),
                format="json",
            )

        self.assertEqual(created.status_code, 201)
        document = SalesDocument.objects.get(pk=created.data["id"])
        self.assertEqual(
            document.invoice_email_status,
            SalesDocument.InvoiceEmailStatus.FAILED,
        )
        self.assertTrue(document.invoice_email_error)
        self.assertIsNotNone(document.invoice_email_last_attempt_at)

        with (
            patch("core.sales_document_emails._send_email", return_value=True) as send_email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            resent = self.client.post(
                f"/api/v1/staff/invoices/cottages/{document.pk}/resend-email/",
                {},
                format="json",
            )

        self.assertEqual(resent.status_code, 200, resent.data)
        self.assertEqual(send_email.call_count, 1)
        self.assertEqual(send_email.call_args.args[2], ["stay@example.com"])
        document.refresh_from_db()
        self.assertEqual(
            document.invoice_email_status,
            SalesDocument.InvoiceEmailStatus.SENT,
        )
        self.assertEqual(document.invoice_email_error, "")
        self.assertIsNotNone(document.invoice_email_sent_at)

        no_invoice_access = get_user_model().objects.create_user(
            username="no-invoice-access",
            password="staff-password",
            is_staff=True,
        )
        self.client.force_authenticate(no_invoice_access)
        denied = self.client.post(
            f"/api/v1/staff/invoices/cottages/{document.pk}/resend-email/",
            {},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)

    def test_invoice_pdf_layout_error_is_recorded_as_failed_email(self):
        self.login_as_staff()
        check_in = date.today() + timedelta(days=7)
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Reservation Guest",
            email="stay@example.com",
            phone="+256700000020",
            check_in=check_in,
            check_out=check_in + timedelta(days=2),
        )
        with (
            patch(
                "core.sales_document_emails._invoice_pdf",
                side_effect=LayoutError("invoice layout too large"),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            created = self.client.post(
                "/api/v1/staff/invoices/cottages/",
                self.payload(
                    reservation_id=reservation.id,
                    items=[
                        {
                            "description": "Lake Cottage stay",
                            "quantity": 1,
                            "unit_cost_ugx": 120000,
                        }
                    ],
                ),
                format="json",
            )

        self.assertEqual(created.status_code, 201)
        document = SalesDocument.objects.get(pk=created.data["id"])
        self.assertEqual(
            document.invoice_email_status,
            SalesDocument.InvoiceEmailStatus.FAILED,
        )
        self.assertEqual(document.invoice_email_error, "invoice layout too large")

    def test_unexpected_invoice_email_error_is_recorded_instead_of_staying_pending(self):
        self.login_as_staff()
        check_in = date.today() + timedelta(days=7)
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Reservation Guest",
            email="stay@example.com",
            phone="+256700000020",
            check_in=check_in,
            check_out=check_in + timedelta(days=2),
        )
        with (
            patch(
                "core.sales_document_emails._invoice_pdf",
                side_effect=RuntimeError("unexpected backend error"),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            created = self.client.post(
                "/api/v1/staff/invoices/cottages/",
                self.payload(
                    reservation_id=reservation.id,
                    items=[
                        {
                            "description": "Lake Cottage stay",
                            "quantity": 1,
                            "unit_cost_ugx": 120000,
                        }
                    ],
                ),
                format="json",
            )

        self.assertEqual(created.status_code, 201)
        document = SalesDocument.objects.get(pk=created.data["id"])
        self.assertEqual(
            document.invoice_email_status,
            SalesDocument.InvoiceEmailStatus.FAILED,
        )
        self.assertIn("RuntimeError", document.invoice_email_error)

    def test_stale_invoice_email_can_be_retried_but_active_send_is_blocked(self):
        self.login_as_staff()
        check_in = date.today() + timedelta(days=7)
        reservation = LodgeReservation.objects.create(
            lodge=self.lodge,
            guest_name="Reservation Guest",
            email="stay@example.com",
            phone="+256700000020",
            check_in=check_in,
            check_out=check_in + timedelta(days=2),
        )
        with (
            patch("core.sales_document_emails._send_email", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            created = self.client.post(
                "/api/v1/staff/invoices/cottages/",
                self.payload(
                    reservation_id=reservation.id,
                    items=[
                        {
                            "description": "Lake Cottage stay",
                            "quantity": 1,
                            "unit_cost_ugx": 120000,
                        }
                    ],
                ),
                format="json",
            )
        document = SalesDocument.objects.get(pk=created.data["id"])
        document.invoice_email_status = SalesDocument.InvoiceEmailStatus.SENDING
        document.invoice_email_last_attempt_at = timezone.now() - timedelta(minutes=6)
        document.save(
            update_fields=("invoice_email_status", "invoice_email_last_attempt_at")
        )

        with (
            patch("core.sales_document_emails._send_email", return_value=True) as send_email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            retried = self.client.post(
                f"/api/v1/staff/invoices/cottages/{document.pk}/resend-email/",
                {},
                format="json",
            )

        self.assertEqual(retried.status_code, 200, retried.data)
        self.assertEqual(send_email.call_count, 1)

        document.refresh_from_db()
        document.invoice_email_status = SalesDocument.InvoiceEmailStatus.SENDING
        document.invoice_email_last_attempt_at = timezone.now()
        document.save(
            update_fields=("invoice_email_status", "invoice_email_last_attempt_at")
        )
        active_attempt = self.client.post(
            f"/api/v1/staff/invoices/cottages/{document.pk}/resend-email/",
            {},
            format="json",
        )
        self.assertEqual(active_attempt.status_code, 409)

    def test_receipt_requires_payment_and_invoices_require_staff_access(self):
        response = self.client.post(
            "/api/v1/staff/invoices/menu/",
            self.payload(document_type="receipt"),
            format="json",
        )
        self.assertEqual(response.status_code, 401)
        resend_unauthorized = self.client.post(
            "/api/v1/staff/invoices/cottages/1/resend-email/",
            {},
            format="json",
        )
        self.assertEqual(resend_unauthorized.status_code, 401)

        self.login_as_staff()
        no_payment = self.client.post(
            "/api/v1/staff/invoices/menu/",
            self.payload(document_type="receipt"),
            format="json",
        )
        self.assertEqual(no_payment.status_code, 400)
        overpaid = self.client.post(
            "/api/v1/staff/invoices/menu/",
            self.payload(amount_paid_ugx=50000),
            format="json",
        )
        self.assertEqual(overpaid.status_code, 400)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="notifications@kalitusi.com",
    EMAIL_HOST="smtp.test",
    RESEND_API_KEY="",
    SUPPORT_TICKET_EMAIL="kalitusinature@gmail.com",
)
class SupportTicketApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.payload = {
            "name": "Support Guest",
            "email": "guest@example.com",
            "phone": "+256700000000",
            "subject": "Booking question",
            "message": "Can you help me with a booking?",
        }

    def test_public_submission_is_saved_and_emailed_to_support(self):
        response = self.client.post(
            "/api/v1/support-tickets/",
            self.payload,
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        ticket = SupportTicket.objects.get()
        self.assertEqual(ticket.name, self.payload["name"])
        self.assertTrue(ticket.email_sent)
        self.assertTrue(response.data["email_sent"])
        self.assertEqual(mail.outbox[0].to, ["kalitusinature@gmail.com"])
        self.assertIn(self.payload["message"], mail.outbox[0].body)

    @patch("core.support_api_views.send_support_ticket_notification", return_value=False)
    def test_ticket_is_kept_in_portal_and_email_failure_is_reported(self, send_email):
        response = self.client.post(
            "/api/v1/support-tickets/",
            self.payload,
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.data["email_sent"])
        self.assertFalse(SupportTicket.objects.get().email_sent)
        send_email.assert_called_once()

    def test_staff_portal_lists_tickets_and_rejects_anonymous_requests(self):
        ticket = SupportTicket.objects.create(**self.payload)
        anonymous_response = self.client.get("/api/v1/staff/support-tickets/")
        staff = get_user_model().objects.create_user(
            username="support-admin",
            password="staff-password",
            is_staff=True,
        )
        staff.groups.add(Group.objects.get(name="Admin"))
        token = Token.objects.create(user=staff)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        staff_response = self.client.get("/api/v1/staff/support-tickets/")

        self.assertEqual(anonymous_response.status_code, 401)
        self.assertEqual(staff_response.status_code, 200)
        self.assertEqual(staff_response.data["count"], 1)
        self.assertEqual(staff_response.data["results"][0]["id"], ticket.pk)
        self.assertEqual(
            staff_response.data["results"][0]["message"],
            self.payload["message"],
        )


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        }
    }
)
class ServiceInquiryApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.payload = {
            "service_type": ServiceInquiry.ServiceType.FORT_PORTAL_TOURS,
            "name": "Tour Guest",
            "email": "tourist@example.com",
            "phone": "+256700000000",
            "message": "Please share tour options.",
        }

    def test_public_submission_saves_typed_inquiry(self):
        response = self.client.post(
            "/api/v1/service-inquiries/",
            self.payload,
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        inquiry = ServiceInquiry.objects.get()
        self.assertEqual(inquiry.service_type, self.payload["service_type"])
        self.assertEqual(inquiry.name, self.payload["name"])
        self.assertEqual(response.data["id"], inquiry.pk)

    def test_public_submission_rejects_unknown_service_type(self):
        response = self.client.post(
            "/api/v1/service-inquiries/",
            {**self.payload, "service_type": "unknown-service"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("service_type", response.data)
        self.assertFalse(ServiceInquiry.objects.exists())

    def test_staff_inbox_filters_by_type_and_requires_page_access(self):
        matching = ServiceInquiry.objects.create(**self.payload)
        ServiceInquiry.objects.create(
            **{
                **self.payload,
                "service_type": ServiceInquiry.ServiceType.NIGHT_CAMPING,
                "email": "camping@example.com",
            }
        )
        anonymous_response = self.client.get("/api/v1/staff/service-inquiries/")

        employee_group, _ = Group.objects.get_or_create(name="Employee")
        employee = get_user_model().objects.create_user(
            username="inquiry-employee",
            password="staff-password",
            is_staff=True,
        )
        employee.groups.add(employee_group)
        employee_token = Token.objects.create(user=employee)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {employee_token.key}"
        )
        unauthorized_response = self.client.get(
            "/api/v1/staff/service-inquiries/"
        )

        admin_group, _ = Group.objects.get_or_create(name="Admin")
        admin = get_user_model().objects.create_user(
            username="inquiry-admin",
            password="staff-password",
            is_staff=True,
        )
        admin.groups.add(admin_group)
        admin_token = Token.objects.create(user=admin)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {admin_token.key}")
        staff_response = self.client.get(
            "/api/v1/staff/service-inquiries/",
            {"service_type": ServiceInquiry.ServiceType.FORT_PORTAL_TOURS},
        )

        self.assertEqual(anonymous_response.status_code, 401)
        self.assertEqual(unauthorized_response.status_code, 403)
        self.assertEqual(staff_response.status_code, 200)
        self.assertEqual(staff_response.data["count"], 1)
        self.assertEqual(staff_response.data["results"][0]["id"], matching.pk)
        self.assertEqual(
            staff_response.data["results"][0]["service_type_label"],
            "Fort Portal Tours",
        )

    def test_staff_inbox_rejects_unknown_service_filter(self):
        admin_group, _ = Group.objects.get_or_create(name="Admin")
        admin = get_user_model().objects.create_user(
            username="inquiry-filter-admin",
            password="staff-password",
            is_staff=True,
        )
        admin.groups.add(admin_group)
        token = Token.objects.create(user=admin)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        response = self.client.get(
            "/api/v1/staff/service-inquiries/",
            {"service_type": "unknown-service"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("service_type", response.data)


@override_settings(
    CUSTOMER_REVIEW_PAGE_URL="https://www.kalitusi.com/customer-review"
)
class CustomerReviewApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.category = Category.objects.create(name="Breakfast")
        self.product = Product.objects.create(
            name="Resort Pancakes",
            category=self.category,
            price_ugx=12000,
        )
        self.other_product = Product.objects.create(
            name="Fresh Juice",
            category=self.category,
            price_ugx=5000,
        )
        self.lodge = Lodge.objects.create(name="Review Cottage", capacity=2)

    def create_completed_order(
        self,
        product=None,
        status=Order.Status.COMPLETED,
        paid=True,
    ):
        order = Order.objects.create(
            guest_name="Review Guest",
            phone="+256700000000",
            email="reviewer@example.com",
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
            status=status,
            payment_status=(
                Order.PaymentStatus.PAID if paid else Order.PaymentStatus.UNPAID
            ),
            total_ugx=product.price_ugx if product else 12000,
        )
        if product:
            OrderItem.objects.create(
                order=order,
                product=product,
                product_name=product.name,
                unit_price_ugx=product.price_ugx,
                quantity=1,
                line_total_ugx=product.price_ugx,
            )
        return order

    def create_completed_stay(
        self,
        lodge=None,
        status=LodgeReservation.Status.COMPLETED,
        paid=True,
    ):
        reservation = LodgeReservation.objects.create(
            lodge=lodge or self.lodge,
            guest_name="Cottage Guest",
            email="stay@example.com",
            phone="+256700000001",
            check_in=date(2025, 6, 10),
            check_out=date(2025, 6, 12),
            status=status,
            total_due_ugx=100000,
        )
        if paid:
            Payment.objects.create(
                reservation=reservation,
                amount_ugx=reservation.total_due_ugx,
                method=Payment.Method.CASH,
                transaction_reference=f"REVIEW-{uuid.uuid4().hex}",
            )
        return reservation

    def create_review_staff_client(self):
        user = get_user_model().objects.create_superuser(
            username="review-request-admin",
            email="review-request-admin@example.com",
            password="review-request-admin-password",
        )
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}"
        )
        return client

    def test_admin_review_request_supports_walk_in_and_single_assigned_review(self):
        staff_client = self.create_review_staff_client()
        order_count = Order.objects.count()
        reservation_count = LodgeReservation.objects.count()
        payload = {
            "customer_name": "Walk-in Reviewer",
            "email": "walkin@example.com",
            "phone": "+256700000009",
            "target_type": "food",
            "target_id": self.product.pk,
            "note": "Visited for lunch",
        }

        created = staff_client.post(
            "/api/v1/staff/review-requests/",
            payload,
            format="json",
        )

        self.assertEqual(created.status_code, 201, created.data)
        review_request = ReviewRequest.objects.get()
        self.assertEqual(review_request.customer_name, "Walk-in Reviewer")
        self.assertEqual(review_request.product, self.product)
        self.assertIsNone(review_request.customer_id)
        self.assertEqual(review_request.created_by.username, "review-request-admin")
        self.assertEqual(created.data["note"], "Visited for lunch")
        self.assertEqual(Order.objects.count(), order_count)
        self.assertEqual(LodgeReservation.objects.count(), reservation_count)
        token = parse_qs(urlsplit(created.data["url"]).query)["token"][0]

        opened = self.client.get("/api/v1/reviews/access/", {"token": token})
        submitted = self.client.post(
            "/api/v1/reviews/access/",
            {"token": token, "rating": 5, "comment": "Excellent lunch."},
            format="json",
        )
        review_request.refresh_from_db()
        duplicate = self.client.post(
            "/api/v1/reviews/access/",
            {"token": token, "rating": 4, "comment": "Another review."},
            format="json",
        )
        review = CustomerReview.objects.get(review_request=review_request)

        self.assertEqual(opened.status_code, 200, opened.data)
        self.assertEqual(opened.data["kind"], "assigned")
        self.assertEqual(opened.data["customer_name"], "Walk-in Reviewer")
        self.assertEqual(opened.data["name"], self.product.name)
        self.assertTrue(review_request.opened_at)
        self.assertEqual(submitted.status_code, 201, submitted.data)
        self.assertEqual(review.reviewer_name, "Walk-in Reviewer")
        self.assertEqual(review.product, self.product)
        self.assertEqual(review.status, CustomerReview.Status.PENDING)
        self.assertTrue(review_request.completed_at)
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(CustomerReview.objects.filter(review_request=review_request).count(), 1)

    def test_review_request_status_updates_when_admin_marks_link_sent(self):
        staff_client = self.create_review_staff_client()
        customer_user = get_user_model().objects.create_user(
            username="existing-review-customer",
            email="existing-review@example.com",
        )
        customer = CustomerProfile.objects.create(
            user=customer_user,
            full_name="Existing Reviewer",
            phone="+256700000008",
        )
        options = staff_client.get(
            "/api/v1/staff/review-requests/options/",
            {"search": "Existing Reviewer"},
        )
        self.assertEqual(options.status_code, 200, options.data)
        self.assertEqual(options.data["customers"][0]["id"], customer.pk)
        created = staff_client.post(
            "/api/v1/staff/review-requests/",
            {
                "customer_id": customer.pk,
                "target_type": "accommodation",
                "target_id": self.lodge.pk,
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["target_type"], "lodge")
        self.assertEqual(created.data["status"], "pending")
        self.assertEqual(created.data["customer_name"], "Existing Reviewer")

        sent = staff_client.post(
            f"/api/v1/staff/review-requests/{created.data['id']}/sent/",
            {},
            format="json",
        )
        listing = staff_client.get("/api/v1/staff/review-requests/")

        self.assertEqual(sent.status_code, 200, sent.data)
        self.assertEqual(listing.data["results"][0]["status"], "sent")

    def test_recent_public_reviews_feed_includes_cottages_and_food_only(self):
        self.product.image_url = (
            "https://res.cloudinary.com/kalitusi/image/upload/pancakes.jpg"
        )
        self.product.save(update_fields=["image_url"])
        self.lodge.image_url = (
            "https://res.cloudinary.com/kalitusi/image/upload/cottage.jpg"
        )
        self.lodge.save(update_fields=["image_url"])
        order = self.create_completed_order(self.product)
        CustomerReview.objects.create(
            product=self.product,
            order=order,
            reviewer_name="Dining Guest",
            reviewer_photo_url=(
                "https://res.cloudinary.com/kalitusi/image/upload/guest.jpg"
            ),
            rating=5,
            comment="A lovely breakfast.",
            status=CustomerReview.Status.PUBLISHED,
        )
        reservation = self.create_completed_stay(paid=False)
        CustomerReview.objects.create(
            lodge=self.lodge,
            reservation=reservation,
            reviewer_name="Stay Guest",
            rating=4,
            comment="A peaceful cottage.",
            status=CustomerReview.Status.PUBLISHED,
        )
        farm_order = self.create_completed_order(self.other_product)
        farm_order.order_type = Order.OrderType.FARM_SALE
        farm_order.save(update_fields=["order_type"])
        CustomerReview.objects.create(
            product=self.other_product,
            order=farm_order,
            reviewer_name="Farm Guest",
            rating=3,
            comment="Fresh produce.",
            status=CustomerReview.Status.PUBLISHED,
        )

        response = self.client.get("/api/v1/reviews/recent/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["reviews"]), 2)
        self.assertEqual(response.data["review_count"], 2)
        self.assertEqual(response.data["average_rating"], 4.5)
        reviews_by_type = {
            review["target_type"]: review for review in response.data["reviews"]
        }
        self.assertEqual(
            reviews_by_type["cottage"]["target_name"],
            "Review Cottage",
        )
        self.assertEqual(
            reviews_by_type["cottage"]["target_image_url"],
            self.lodge.image_url,
        )
        self.assertEqual(
            reviews_by_type["food"]["target_name"],
            "Resort Pancakes",
        )
        self.assertEqual(
            reviews_by_type["food"]["target_image_url"],
            self.product.image_url,
        )
        self.assertEqual(
            reviews_by_type["food"]["reviewer_photo_url"],
            "https://res.cloudinary.com/kalitusi/image/upload/guest.jpg",
        )
        self.assertNotIn(
            "Farm Guest",
            [review["reviewer_name"] for review in response.data["reviews"]],
        )

    def test_completed_order_customer_can_rate_a_purchased_product_once(self):
        order = self.create_completed_order(self.product)
        token = product_review_token(order, self.product)
        payload = {
            "token": token,
            "rating": 5,
            "comment": "Fresh and delicious.",
        }

        access_response = self.client.get(
            "/api/v1/reviews/access/",
            {"token": token},
        )
        order_response = self.client.post(
            "/api/v1/orders/track/",
            {"number": order.number, "email": order.email},
            format="json",
        )
        response = self.client.post(
            "/api/v1/reviews/access/",
            payload,
            format="json",
        )
        duplicate_response = self.client.post(
            "/api/v1/reviews/access/",
            payload,
            format="json",
        )
        review = CustomerReview.objects.get(order=order)
        self.assertEqual(review.status, CustomerReview.Status.PENDING)
        list_response = self.client.get(
            f"/api/v1/products/{self.product.slug}/reviews/"
        )
        product_response = self.client.get("/api/v1/products/")

        self.assertEqual(access_response.status_code, 200)
        self.assertEqual(access_response.data["kind"], "product")
        self.assertTrue(access_response.data["can_review"])
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["reviewer_name"], "Review Guest")
        self.assertEqual(duplicate_response.status_code, 400)
        self.assertEqual(list_response.data["review_count"], 0)
        self.assertIsNone(list_response.data["average_rating"])
        self.assertFalse(list_response.data["reviews"])
        rated_product = next(
            item for item in product_response.data if item["slug"] == self.product.slug
        )
        self.assertEqual(rated_product["review_count"], 0)

        review.status = CustomerReview.Status.PUBLISHED
        review.save(update_fields=["status"])
        list_response = self.client.get(
            f"/api/v1/products/{self.product.slug}/reviews/"
        )
        product_response = self.client.get("/api/v1/products/")
        self.assertEqual(list_response.data["review_count"], 1)
        self.assertEqual(list_response.data["average_rating"], 5.0)
        rated_product = next(
            item for item in product_response.data if item["slug"] == self.product.slug
        )
        self.assertEqual(rated_product["review_count"], 1)
        self.assertEqual(rated_product["average_rating"], 5.0)
        self.assertEqual(order_response.status_code, 200)
        self.assertEqual(len(order_response.data["review_links"]), 1)
        self.assertTrue(
            order_response.data["review_links"][0]["url"].startswith(
                "https://www.kalitusi.com/customer-review?token="
            )
        )
        self.assertEqual(CustomerReview.objects.count(), 1)

    def test_public_review_submission_is_pending_and_duplicate_safe(self):
        payload = {
            "product": self.product.pk,
            "reviewer_name": "Public Guest",
            "email": "public@example.com",
            "rating": 4,
            "comment": "A lovely product.",
            "submission_key": str(uuid.uuid4()),
        }

        response = self.client.post(
            "/api/v1/reviews/submissions/",
            payload,
            format="json",
        )
        duplicate = self.client.post(
            "/api/v1/reviews/submissions/",
            payload,
            format="json",
        )
        public_reviews = self.client.get(
            f"/api/v1/products/{self.product.slug}/reviews/"
        )
        product_list = self.client.get("/api/v1/products/")
        homepage_reviews = self.client.get("/api/v1/reviews/recent/")

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], CustomerReview.Status.PENDING)
        self.assertNotIn("email", response.data)
        self.assertEqual(duplicate.status_code, 200, duplicate.data)
        self.assertEqual(CustomerReview.objects.filter(product=self.product).count(), 1)
        self.assertEqual(public_reviews.data["review_count"], 0)
        self.assertFalse(public_reviews.data["reviews"])
        listed_product = next(
            item for item in product_list.data if item["slug"] == self.product.slug
        )
        self.assertEqual(listed_product["review_count"], 0)
        self.assertNotIn(
            "Public Guest",
            [review["reviewer_name"] for review in homepage_reviews.data["reviews"]],
        )

    def test_public_review_submission_validates_honeypot_rating_and_product(self):
        base_payload = {
            "product": self.product.pk,
            "reviewer_name": "Public Guest",
            "rating": 5,
            "comment": "A lovely product.",
            "submission_key": str(uuid.uuid4()),
        }
        bot_submission = self.client.post(
            "/api/v1/reviews/submissions/",
            {**base_payload, "website": "spam.example"},
            format="json",
        )
        invalid_rating = self.client.post(
            "/api/v1/reviews/submissions/",
            {**base_payload, "submission_key": str(uuid.uuid4()), "rating": 6},
            format="json",
        )
        invalid_product = self.client.post(
            "/api/v1/reviews/submissions/",
            {
                **base_payload,
                "submission_key": str(uuid.uuid4()),
                "product": 999999,
            },
            format="json",
        )

        self.assertEqual(bot_submission.status_code, 400)
        self.assertEqual(invalid_rating.status_code, 400)
        self.assertEqual(invalid_product.status_code, 400)
        self.assertFalse(CustomerReview.objects.exists())

    def test_staff_can_moderate_reviews_and_only_published_reviews_are_public(self):
        review = CustomerReview.objects.create(
            product=self.product,
            reviewer_name="Moderation Guest",
            email="moderation@example.com",
            rating=4,
            comment="Please review this submission.",
        )
        staff_user = get_user_model().objects.create_user(
            username="reviews-manager",
            password="reviews-manager-password",
            is_staff=True,
        )
        manager_role = Group.objects.get(name="Manager")
        staff_user.groups.add(manager_role)
        StaffRolePageGrant.objects.get_or_create(
            group=manager_role,
            page_id="reviews",
        )
        staff_client = APIClient()
        staff_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=staff_user).key}"
            )
        )
        unauthorized_user = get_user_model().objects.create_user(
            username="reviews-unauthorized",
            password="reviews-unauthorized-password",
            is_staff=True,
        )
        unauthorized_client = APIClient()
        unauthorized_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=unauthorized_user).key}"
            )
        )

        denied = unauthorized_client.get("/api/v1/staff/reviews/")
        listing = staff_client.get(
            "/api/v1/staff/reviews/",
            {
                "product": self.product.pk,
                "rating": 4,
                "status": "pending",
                "search": "Moderation Guest",
            },
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(listing.data["count"], 1)
        self.assertEqual(listing.data["results"][0]["email"], "moderation@example.com")
        self.assertEqual(listing.data["stats"]["pending"], 1)
        self.assertEqual(
            listing.data["review_url"],
            "https://www.kalitusi.com/customer-review",
        )

        published = staff_client.patch(
            f"/api/v1/staff/reviews/{review.pk}/",
            {"status": CustomerReview.Status.PUBLISHED},
            format="json",
        )
        public_reviews = self.client.get(
            f"/api/v1/products/{self.product.slug}/reviews/"
        )
        self.assertEqual(published.status_code, 200, published.data)
        self.assertEqual(public_reviews.data["review_count"], 1)
        self.assertNotIn("email", public_reviews.data["reviews"][0])

        hidden = staff_client.patch(
            f"/api/v1/staff/reviews/{review.pk}/",
            {"status": CustomerReview.Status.HIDDEN},
            format="json",
        )
        public_reviews = self.client.get(
            f"/api/v1/products/{self.product.slug}/reviews/"
        )
        self.assertEqual(hidden.status_code, 200, hidden.data)
        self.assertTrue(CustomerReview.objects.filter(pk=review.pk).exists())
        self.assertEqual(public_reviews.data["review_count"], 0)

        restored = staff_client.patch(
            f"/api/v1/staff/reviews/{review.pk}/",
            {"status": CustomerReview.Status.PUBLISHED},
            format="json",
        )
        deleted = staff_client.delete(f"/api/v1/staff/reviews/{review.pk}/")
        self.assertEqual(restored.status_code, 200, restored.data)
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(CustomerReview.objects.filter(pk=review.pk).exists())

    def test_guest_photo_upload_requires_consent_and_is_saved(self):
        order = self.create_completed_order(self.product)
        token = product_review_token(order, self.product)
        image = SimpleUploadedFile(
            "guest.png",
            b"test-image",
            content_type="image/png",
        )
        payload = {
            "token": token,
            "rating": "5",
            "comment": "A lovely breakfast.",
            "image_file": image,
        }

        with patch(
            "core.review_api_views._upload_cloudinary_image",
            return_value={
                "secure_url": "https://res.cloudinary.com/kalitusi/guest.png",
                "public_id": "kalitusi/guest-reviews/test",
            },
        ) as upload:
            no_consent_response = self.client.post(
                "/api/v1/reviews/access/",
                payload,
                format="multipart",
            )
            self.assertEqual(no_consent_response.status_code, 400)
            upload.assert_not_called()

            payload["photo_consent"] = "true"
            payload["image_file"] = SimpleUploadedFile(
                "guest.png",
                b"test-image",
                content_type="image/png",
            )
            response = self.client.post(
                "/api/v1/reviews/access/",
                payload,
                format="multipart",
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.data["reviewer_photo_url"],
            "https://res.cloudinary.com/kalitusi/guest.png",
        )
        review = CustomerReview.objects.get(order=order)
        self.assertEqual(
            review.reviewer_photo_public_id,
            "kalitusi/guest-reviews/test",
        )
        upload.assert_called_once()

    def test_product_review_link_requires_completed_paid_matching_order_item(self):
        incomplete_order = self.create_completed_order(
            self.product,
            status=Order.Status.NEW,
        )
        unpaid_order = self.create_completed_order(self.product, paid=False)
        other_product_order = self.create_completed_order(self.other_product)
        ineligible_tokens = (
            product_review_token(incomplete_order, self.product),
            product_review_token(unpaid_order, self.product),
            product_review_token(other_product_order, self.product),
        )

        for token in ineligible_tokens:
            with self.subTest(token=token):
                response = self.client.get(
                    "/api/v1/reviews/access/",
                    {"token": token},
                )
                self.assertEqual(response.status_code, 404)

        legacy_post = self.client.post(
            f"/api/v1/products/{self.product.slug}/reviews/",
            {"rating": 4, "comment": "Good."},
            format="json",
        )
        self.assertEqual(legacy_post.status_code, 405)
        self.assertEqual(CustomerReview.objects.count(), 0)

    def test_product_review_rating_must_be_between_one_and_five(self):
        order = self.create_completed_order(self.product)
        token = product_review_token(order, self.product)
        payload = {
            "token": token,
            "comment": "A test review.",
        }

        for rating in (0, 6):
            with self.subTest(rating=rating):
                response = self.client.post(
                    "/api/v1/reviews/access/",
                    {**payload, "rating": rating},
                    format="json",
                )
                self.assertEqual(response.status_code, 400)

        self.assertEqual(CustomerReview.objects.count(), 0)

    def test_checked_out_guest_can_rate_their_cottage_once(self):
        reservation = self.create_completed_stay(paid=False)
        token = lodge_review_token(reservation)
        payload = {
            "token": token,
            "rating": 4,
            "comment": "A peaceful stay.",
        }

        access_response = self.client.get(
            "/api/v1/reviews/access/",
            {"token": token},
        )
        reservation_response = self.client.post(
            "/api/v1/reservations/track/",
            {"reference": reservation.reference, "email": reservation.email},
            format="json",
        )
        response = self.client.post(
            "/api/v1/reviews/access/",
            payload,
            format="json",
        )
        duplicate_response = self.client.post(
            "/api/v1/reviews/access/",
            payload,
            format="json",
        )
        list_response = self.client.get(f"/api/v1/lodges/{self.lodge.slug}/reviews/")
        lodge_response = self.client.get("/api/v1/lodges/")

        self.assertEqual(access_response.status_code, 200)
        self.assertEqual(access_response.data["kind"], "lodge")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["reviewer_name"], "Cottage Guest")
        self.assertEqual(duplicate_response.status_code, 400)
        self.assertEqual(list_response.data["review_count"], 0)
        self.assertFalse(list_response.data["reviews"])
        rated_lodge = next(
            item for item in lodge_response.data if item["slug"] == self.lodge.slug
        )
        self.assertEqual(rated_lodge["review_count"], 0)

        CustomerReview.objects.filter(reservation=reservation).update(
            status=CustomerReview.Status.PUBLISHED,
        )
        list_response = self.client.get(f"/api/v1/lodges/{self.lodge.slug}/reviews/")
        lodge_response = self.client.get("/api/v1/lodges/")
        self.assertEqual(list_response.data["review_count"], 1)
        rated_lodge = next(
            item for item in lodge_response.data if item["slug"] == self.lodge.slug
        )
        self.assertEqual(rated_lodge["review_count"], 1)
        self.assertEqual(reservation_response.status_code, 200)
        self.assertIn("/customer-review?token=", reservation_response.data["review_url"])
        self.assertEqual(CustomerReview.objects.count(), 1)

    def test_cottage_review_link_requires_checkout_but_not_payment(self):
        pending_stay = self.create_completed_stay(
            status=LodgeReservation.Status.PENDING,
            paid=False,
        )
        unpaid_stay = self.create_completed_stay(paid=False)
        zero_due_stay = self.create_completed_stay(paid=False)
        zero_due_stay.total_due_ugx = 0
        zero_due_stay.save(update_fields=["total_due_ugx"])

        for reservation in (pending_stay,):
            with self.subTest(reference=reservation.reference):
                token = lodge_review_token(reservation)
                response = self.client.get(
                    "/api/v1/reviews/access/",
                    {"token": token},
                )
                self.assertEqual(response.status_code, 404)

        for reservation in (unpaid_stay, zero_due_stay):
            with self.subTest(reference=reservation.reference):
                token = lodge_review_token(reservation)
                response = self.client.get(
                    "/api/v1/reviews/access/",
                    {"token": token},
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.data["can_review"])
        self.assertEqual(CustomerReview.objects.count(), 0)

    def test_checked_out_unpaid_stay_gets_separate_clickable_review_email(self):
        order = self.create_completed_order(self.product)
        reservation = self.create_completed_stay(paid=False)

        with patch("core.email_notifications._send_email") as send_email:
            notify_order_updated(
                order,
                Order.Status.READY,
                Order.PaymentStatus.PAID,
            )
        order_invitation = next(
            call
            for call in send_email.call_args_list
            if call.args[0].startswith("Rate your Kalitusi order -")
        )
        self.assertIn("Resort Pancakes", order_invitation.args[1])
        self.assertIn("1 star:", order_invitation.args[1])
        self.assertIn("&rating=5", order_invitation.args[1])
        self.assertIn(
            "&amp;rating=5",
            order_invitation.kwargs["html_message"],
        )

        with patch("core.email_notifications._send_email") as send_email:
            notify_reservation_status(
                reservation,
                LodgeReservation.Status.CHECKED_IN,
            )
        reservation_invitation = next(
            call
            for call in send_email.call_args_list
            if call.args[0].startswith("Rate your Kalitusi stay -")
        )
        self.assertIn("Review Cottage", reservation_invitation.args[1])
        self.assertIn("&rating=5", reservation_invitation.args[1])
        self.assertIn(
            "&amp;rating=5",
            reservation_invitation.kwargs["html_message"],
        )

    def test_stay_checkout_email_combines_cottage_and_matching_food_reviews(self):
        reservation = self.create_completed_stay(paid=False)
        reservation.email = "reviewer@example.com"
        reservation.save(update_fields=["email"])

        matching_order = self.create_completed_order(self.product)
        matching_order.order_date = reservation.check_in + timedelta(days=1)
        matching_order.save(update_fields=["order_date"])

        wrong_email_order = self.create_completed_order(self.other_product)
        wrong_email_order.email = "different@example.com"
        wrong_email_order.order_date = matching_order.order_date
        wrong_email_order.save(update_fields=["email", "order_date"])

        outside_stay_order = self.create_completed_order(self.other_product)
        outside_stay_order.email = reservation.email
        outside_stay_order.order_date = reservation.check_out + timedelta(days=1)
        outside_stay_order.save(update_fields=["email", "order_date"])

        with patch("core.email_notifications._send_email") as send_email:
            notify_reservation_status(
                reservation,
                LodgeReservation.Status.CHECKED_IN,
            )

        review_emails = [
            call
            for call in send_email.call_args_list
            if call.args[0].startswith("Rate your Kalitusi stay")
        ]
        self.assertEqual(len(review_emails), 1)
        invitation = review_emails[0]
        self.assertIn("Cottage: Review Cottage", invitation.args[1])
        self.assertIn("Food: Resort Pancakes", invitation.args[1])
        self.assertNotIn("Fresh Juice", invitation.args[1])
        self.assertIn("Rate your Kalitusi stay and food", invitation.args[0])

    def test_food_review_email_is_deferred_during_matching_stay(self):
        reservation = self.create_completed_stay(
            status=LodgeReservation.Status.CHECKED_IN,
            paid=False,
        )
        reservation.email = "reviewer@example.com"
        reservation.save(update_fields=["email"])
        order = self.create_completed_order(self.product)
        order.order_date = reservation.check_in
        order.save(update_fields=["order_date"])

        with patch("core.email_notifications._send_email") as send_email:
            notify_order_updated(
                order,
                Order.Status.READY,
                Order.PaymentStatus.PAID,
            )

        self.assertFalse(
            any(
                call.args[0].startswith("Rate your Kalitusi order -")
                for call in send_email.call_args_list
            )
        )

    def test_unpaid_order_and_not_checked_out_stay_do_not_get_review_invitations(self):
        order = self.create_completed_order(self.product, paid=False)
        reservation = self.create_completed_stay(
            status=LodgeReservation.Status.PENDING,
            paid=False,
        )

        with patch("core.email_notifications._send_email") as send_email:
            notify_order_updated(
                order,
                Order.Status.READY,
                Order.PaymentStatus.UNPAID,
            )
        self.assertFalse(
            any(
                call.args[0].startswith("Rate your Kalitusi order -")
                for call in send_email.call_args_list
            )
        )

        with patch("core.email_notifications._send_email") as send_email:
            notify_reservation_status(
                reservation,
                None,
            )
        self.assertFalse(
            any(
                call.args[0].startswith("Rate your Kalitusi stay -")
                for call in send_email.call_args_list
            )
        )


class SystemSettingsApiTests(TestCase):
    def setUp(self):
        cache.delete("system_settings.time_zone")
        self.client = APIClient()
        self.admin = get_user_model().objects.create_superuser(
            username="settings-admin",
            email="admin@example.com",
            password="test-password",
        )
        self.staff = get_user_model().objects.create_user(
            username="settings-staff",
            password="test-password",
            is_staff=True,
        )

    def tearDown(self):
        cache.delete("system_settings.time_zone")

    def test_staff_can_read_configuration_but_only_superusers_can_update(self):
        self.client.force_authenticate(self.staff)
        response = self.client.get("/api/v1/staff/settings/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["configuration"]["default_currency"], "UGX")
        self.assertFalse(response.data["capabilities"]["can_manage_business"])

        denied = self.client.patch(
            "/api/v1/staff/settings/",
            {"business_name": "Changed Resort"},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(
            ResortConfiguration.objects.get(pk=1).business_name,
            "Kalitusi Nature Resort",
        )

    def test_superuser_updates_general_preferences_and_audit(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            "/api/v1/staff/settings/",
            {
                "date_format": "YMD",
                "time_format": "12h",
                "time_zone": "UTC",
                "financial_year_start_month": 7,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["configuration"]["date_format"], "YMD")
        self.assertEqual(response.data["configuration"]["financial_year_start_month"], 7)
        audit = SystemSettingsAuditLog.objects.get(category="general")
        self.assertEqual(audit.actor, self.admin)
        self.assertEqual(audit.changes["time_zone"]["new"], "UTC")

    def test_non_ugx_currency_is_rejected_to_prevent_mislabelled_amounts(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            "/api/v1/staff/settings/",
            {"default_currency": "USD"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("default_currency", response.data)

    def test_superuser_can_assign_existing_roles_and_role_changes_are_audited(self):
        role, _ = Group.objects.get_or_create(name="Purchasing Accountant")
        self.client.force_authenticate(self.admin)
        role_list = self.client.get("/api/v1/staff/account-roles/")
        self.assertEqual(role_list.status_code, 200)
        self.assertTrue(any(item["name"] == role.name for item in role_list.data))
        created = self.client.post(
            "/api/v1/staff/accounts/",
            {
                "username": "new-operator",
                "email": "operator@example.com",
                "roles": [role.name],
            },
            format="json",
        )

        self.assertEqual(created.status_code, 201)
        user_id = created.data["staff"]["id"]
        self.assertEqual(created.data["staff"]["roles"], [role.name])
        self.assertTrue(
            SystemSettingsAuditLog.objects.filter(
                category="users",
                target_id=str(user_id),
                source="account_create",
            ).exists()
        )

        updated = self.client.patch(
            f"/api/v1/staff/accounts/{user_id}/",
            {"roles": []},
            format="json",
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.data["roles"], [])
        role_change = SystemSettingsAuditLog.objects.filter(
            target_id=str(user_id),
            source="account_update",
        ).get()
        self.assertEqual(role_change.changes["roles"]["old"], [role.name])
        self.assertEqual(role_change.changes["roles"]["new"], [])

    def test_accounting_settings_reuse_existing_api_and_write_central_audit(self):
        manager, _ = Group.objects.get_or_create(name="Purchasing Manager")
        self.admin.groups.add(manager)
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            "/api/v1/staff/purchasing/settings/",
            {"approval_threshold_ugx": "125000"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        audit = SystemSettingsAuditLog.objects.get(category="accounting")
        self.assertEqual(audit.source, "purchasing_settings")
        self.assertEqual(audit.changes["approval_threshold_ugx"]["new"], "125000.00")

    def test_finance_overview_defaults_to_configured_financial_year(self):
        today = timezone.localdate()
        start_month = 7
        start_year = today.year if today.month >= start_month else today.year - 1
        ResortConfiguration.objects.create(financial_year_start_month=start_month)
        Group.objects.get_or_create(name="Purchasing Manager")
        self.admin.groups.add(Group.objects.get(name="Purchasing Manager"))
        self.client.force_authenticate(self.admin)

        response = self.client.get("/api/v1/staff/purchasing/finance/overview/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["period"]["start"],
            date(start_year, start_month, 1).isoformat(),
        )
        self.assertEqual(response.data["period"]["end"], today.isoformat())

    @patch("core.email_notifications._send_with_resend_api", return_value=True)
    def test_business_identity_is_used_for_outbound_emails(self, send_email):
        ResortConfiguration.objects.create(
            business_name="Green Valley Lodge",
            business_phone="+256 700 000 111",
            business_logo_url="https://res.cloudinary.com/example/image/upload/logo.png",
        )

        with override_settings(RESEND_API_KEY="configured", DEFAULT_FROM_EMAIL="noreply@example.com"):
            result = _send_email(
                "Your Kalitusi order",
                "Thank you for choosing Kalitusi Nature Resort. Call +256 772 957 573.",
                ["guest@example.com"],
                "test_identity",
                '<img src="https://kalitusi-nature-resort.odoo.com/web/image/website/1/logo/Kalitusi%20Nature%20Resort?unique=7d8d223">'
                "<strong>Kalitusi Nature Resort</strong>",
                from_name="Kalitusi Management",
            )

        self.assertTrue(result)
        sent_subject, sent_message, _, _, sent_html, _ = send_email.call_args.args
        self.assertEqual(sent_subject, "Your Green Valley Lodge order")
        self.assertIn("Green Valley Lodge", sent_message)
        self.assertIn("+256 700 000 111", sent_message)
        self.assertIn("https://res.cloudinary.com/example/image/upload/logo.png", sent_html)
        self.assertNotIn("Kalitusi Nature Resort", sent_html)
        self.assertEqual(
            send_email.call_args.kwargs["from_email"],
            "Kalitusi Management <noreply@example.com>",
        )

    def test_users_and_roles_apis_are_superuser_only(self):
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get("/api/v1/staff/accounts/").status_code, 403)
        self.assertEqual(self.client.get("/api/v1/staff/account-roles/").status_code, 403)
