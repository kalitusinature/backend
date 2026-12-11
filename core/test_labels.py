from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from .models import Category, LabelBatch, LabelIdentifier, Product


class BarcodeLabelSystemTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="barcode-admin",
            email="barcode@example.com",
            password="test-password",
        )
        self.token = Token.objects.create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        self.category = Category.objects.create(name="Test Beverages")
        self.product = Product.objects.create(
            name="Test Water 500ml",
            category=self.category,
            price_ugx=1500,
            sku="W500",
            barcode="1234567890123",
            track_stock=True,
            is_available=True,
            allow_sales=True,
        )

    def test_generate_activate_duplicate_and_reconcile_individual_labels(self):
        response = self.client.post(
            reverse("staff_api_label_batches"),
            {
                "product": self.product.pk,
                "code_type": "individual_qr",
                "quantity": 3,
                "label_width_mm": "50",
                "label_height_mm": "30",
                "displayed_price_ugx": 1500,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        batch = response.json()
        identifiers = batch["identifiers"]
        self.assertEqual(len(identifiers), 3)

        identifier = identifiers[0]["identifier"]
        activation = self.client.post(
            reverse("staff_api_label_item_action"),
            {"identifier": identifier, "action": "activate"},
            format="json",
        )
        self.assertEqual(activation.status_code, 200)
        item = LabelIdentifier.objects.get(identifier=identifier)
        self.assertEqual(item.status, "activated")
        batch_record = LabelBatch.objects.get(pk=batch["id"])
        self.assertEqual(batch_record.quantity_attached, 1)
        self.assertEqual(batch_record.quantity_unused, 0)

        resolved = self.client.post(
            reverse("staff_api_pos_resolve"),
            {"code": identifiers[0]["qr_payload"]},
            format="json",
        )
        self.assertEqual(resolved.status_code, 200)
        self.assertEqual(resolved.json()["type"], "individual")
        self.assertEqual(resolved.json()["identifier"], identifier)

        duplicate = self.client.post(
            reverse("staff_api_label_item_action"),
            {"identifier": identifier, "action": "activate"},
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400)

        reconcile = self.client.post(
            reverse("staff_api_label_reconcile", args=[batch["id"]]),
            {"action": "damaged", "quantity": 2, "reason": "Damaged in transit"},
            format="json",
        )
        self.assertEqual(reconcile.status_code, 200)
        self.assertEqual(reconcile.json()["quantity_damaged"], 2)

    def test_activation_rejects_unavailable_statuses_and_updates_unused_counts(self):
        response = self.client.post(
            reverse("staff_api_label_batches"),
            {
                "product": self.product.pk,
                "code_type": "individual_qr",
                "quantity": 6,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        batch = LabelBatch.objects.get(pk=response.json()["id"])
        identifiers = list(batch.identifiers.all())

        identifiers[0].status = LabelIdentifier.Status.UNUSED
        identifiers[0].save(update_fields=("status",))
        batch.quantity_unused = 1
        batch.save(update_fields=("quantity_unused",))
        activation = self.client.post(
            reverse("staff_api_label_item_action"),
            {"identifier": identifiers[0].identifier, "action": "activate"},
            format="json",
        )
        self.assertEqual(activation.status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.quantity_attached, 1)
        self.assertEqual(batch.quantity_unused, 0)

        for item, status_value in zip(
            identifiers[1:],
            (
                LabelIdentifier.Status.DAMAGED,
                LabelIdentifier.Status.LOST,
                LabelIdentifier.Status.VOIDED,
                LabelIdentifier.Status.SOLD,
                LabelIdentifier.Status.ACTIVATED,
            ),
        ):
            item.status = status_value
            item.save(update_fields=("status",))
            rejected = self.client.post(
                reverse("staff_api_label_item_action"),
                {"identifier": item.identifier, "action": "activate"},
                format="json",
            )
            self.assertEqual(rejected.status_code, 400, status_value)

        batch.refresh_from_db()
        self.assertEqual(batch.quantity_attached, 1)
        self.assertEqual(batch.quantity_unused, 0)

    def test_resolve_pos_barcode_to_current_product(self):
        response = self.client.post(
            reverse("staff_api_pos_resolve"),
            {"code": "1234567890123"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "product")
        self.assertEqual(data["product"]["name"], "Test Water 500ml")
        self.assertEqual(data["product"]["price_ugx"], 1500)

    def test_product_qr_resolves_without_item_activation(self):
        response = self.client.post(
            reverse("staff_api_label_batches"),
            {
                "product": self.product.pk,
                "code_type": "product_qr",
                "quantity": 2,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        code = response.json()["identifiers"][0]["qr_payload"]

        resolved = self.client.post(
            reverse("staff_api_pos_resolve"),
            {"code": code},
            format="json",
        )
        self.assertEqual(resolved.status_code, 200)
        self.assertEqual(resolved.json()["type"], "product")
        self.assertEqual(resolved.json()["product"]["id"], self.product.pk)

    def test_individual_item_identifiers_remain_unique_between_batches(self):
        payload = {
            "product": self.product.pk,
            "code_type": "both",
            "quantity": 2,
        }
        first = self.client.post(
            reverse("staff_api_label_batches"), payload, format="json"
        )
        second = self.client.post(
            reverse("staff_api_label_batches"), payload, format="json"
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        first_ids = {row["identifier"] for row in first.json()["identifiers"]}
        second_ids = {row["identifier"] for row in second.json()["identifiers"]}
        self.assertFalse(first_ids.intersection(second_ids))

        scanned_barcode = second.json()["identifiers"][0]["barcode_payload"]
        resolved = self.client.post(
            reverse("staff_api_pos_resolve"),
            {"code": scanned_barcode},
            format="json",
        )
        self.assertEqual(resolved.status_code, 400)
        self.assertIn("not available", str(resolved.json()).lower())
