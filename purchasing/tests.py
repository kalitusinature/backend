from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile
from xml.etree import ElementTree

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Sum
from django.test import TestCase
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from core.models import (
    Category,
    Lodge,
    Order,
    OrderItem,
    Payment,
    Product,
    SalesDocument,
    StaffRolePageGrant,
)
from .models import (
    BusinessLiability,
    CashFinanceAccount,
    CashFinanceTransaction,
    EmployeeAdvanceRepayment,
    EmployeeRequestDisbursement,
    EmployeeSelfServiceRequest,
    EmployeeSelfServiceRequestHistory,
    FinanceAccount,
    FinanceDepartment,
    FinanceEmployee,
    FinanceExpenseCategory,
    FinanceJobPosition,
    GoodsReceipt,
    InventoryCustomerReturn,
    InventoryStockBalance,
    InventoryStockBatch,
    InventoryLocation,
    InventoryStockMovement,
    InventoryStockTransfer,
    JournalEntry,
    JournalLine,
    ManualFinanceTransaction,
    PayrollAttendance,
    PayrollAttendanceAudit,
    PayrollLine,
    PayrollPeriod,
    PaymentAllocation,
    PurchaseOrder,
    PurchasingItem,
    PurchasingSettings,
    Recipe,
    RecipeCostHistory,
    RecipeIngredient,
    RecipeVersion,
    StockAdjustmentRecord,
    StaffExpenseRequest,
    StaffEmployeeAssignmentHistory,
    StaffManagementAuditLog,
    StaffTask,
    Supplier,
    SupplierInvoice,
    SupplierPayment,
)
from .serializers import invoice_outstanding
from .services import create_journal_entry, post_inventory_movement


class PurchasingApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(
            username="purchasing-manager",
            password="manager-test-password",
            is_staff=True,
        )
        self.manager.groups.add(Group.objects.get(name="Purchasing Manager"))
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.manager).key}"
        )
        self.supplier = Supplier.objects.create(
            name="Fresh Foods Ltd",
            created_by=self.manager,
        )
        self.item = PurchasingItem.objects.create(
            name="Rice",
            category="Dry goods",
            sku="RICE-01",
            item_type=PurchasingItem.ItemType.STOCK,
            unit_of_measure="kg",
        )
        self.cash_account = FinanceAccount.objects.get(code="1000")

    def test_inventory_location_can_be_created_and_duplicate_name_is_rejected(self):
        response = self.client.post(
            "/api/v1/staff/purchasing/inventory/locations/",
            {
                "name": "Kitchen Annex",
                "code": "KITCHEN-ANNEX",
                "location_type": "kitchen",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["name"], "Kitchen Annex")
        self.assertEqual(response.data["location_type"], "kitchen")
        self.assertTrue(response.data["is_active"])

        duplicate = self.client.post(
            "/api/v1/staff/purchasing/inventory/locations/",
            {
                "name": "kitchen annex",
                "code": "KITCHEN-ANNEX-2",
                "location_type": "store",
            },
            format="json",
        )

        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("name", duplicate.data)
        self.assertEqual(InventoryLocation.objects.filter(name__iexact="Kitchen Annex").count(), 1)

    def test_inventory_item_sku_is_generated_when_not_supplied(self):
        ingredient = self.client.post(
            "/api/v1/staff/purchasing/inventory/recipes/ingredients/",
            {
                "name": "Rosemary",
                "category": "Herbs",
                "item_type": "stock",
                "unit_of_measure": "bunch",
            },
            format="json",
        )

        self.assertEqual(ingredient.status_code, 201, ingredient.data)
        self.assertRegex(ingredient.data["sku"], r"^INV-[A-F0-9]{6}$")

        stock_item = self.client.post(
            "/api/v1/staff/purchasing/inventory/stock/",
            {"name": "Bar towels", "unit": "each"},
            format="json",
        )

        self.assertEqual(stock_item.status_code, 201, stock_item.data)
        self.assertRegex(stock_item.data["sku"], r"^INV-[A-F0-9]{6}$")
        self.assertNotEqual(ingredient.data["sku"], stock_item.data["sku"])

    def test_purchasing_overview_date_filter_applies_to_trend_and_recent_purchases(self):
        today = date.today()
        yesterday = today - timedelta(days=1)
        SupplierInvoice.objects.create(
            supplier=self.supplier,
            supplier_invoice_number="FILTER-OLD-001",
            invoice_date=yesterday,
            total_ugx=Decimal("1000.00"),
            status=SupplierInvoice.Status.UNPAID,
        )
        SupplierInvoice.objects.create(
            supplier=self.supplier,
            supplier_invoice_number="FILTER-TODAY-001",
            invoice_date=today,
            total_ugx=Decimal("500.00"),
            status=SupplierInvoice.Status.UNPAID,
        )

        response = self.client.get(
            "/api/v1/staff/purchasing/overview/",
            {
                "range": "custom",
                "start": today.isoformat(),
                "end": today.isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            Decimal(response.data["metrics"]["total_purchases_ugx"]),
            Decimal("500.00"),
        )
        self.assertEqual(
            sum(Decimal(row["total"]) for row in response.data["monthly_trend"]),
            Decimal("500.00"),
        )
        self.assertEqual(
            [row["supplier_invoice_number"] for row in response.data["recent_purchases"]],
            ["FILTER-TODAY-001"],
        )

    def create_order(self):
        response = self.client.post(
            "/api/v1/staff/purchasing/purchase-orders/",
            {
                "supplier": self.supplier.pk,
                "order_date": date.today().isoformat(),
                "expected_delivery_date": (date.today() + timedelta(days=2)).isoformat(),
                "delivery_location": "Main store",
                "items": [
                    {
                        "item": self.item.pk,
                        "quantity": "10.000",
                        "unit_of_measure": "kg",
                        "unit_price_ugx": "1000.00",
                        "discount_percent": "0",
                        "tax_percent": "0",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def order_and_receipt(self):
        order_data = self.create_order()
        order_id = order_data["id"]
        response = self.client.post(
            f"/api/v1/staff/purchasing/purchase-orders/{order_id}/submit/",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], PurchaseOrder.Status.PENDING_APPROVAL)
        response = self.client.post(
            f"/api/v1/staff/purchasing/purchase-orders/{order_id}/approve/",
            {"decision": "approved", "notes": "Approved for testing"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        response = self.client.post(
            f"/api/v1/staff/purchasing/purchase-orders/{order_id}/mark-ordered/",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        return order_data

    def test_receiving_changes_stock_and_posts_balanced_journal(self):
        order = self.order_and_receipt()
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity_on_hand, Decimal("0"))

        response = self.client.post(
            "/api/v1/staff/purchasing/goods-received/",
            {
                "purchase_order": order["id"],
                "received_date": date.today().isoformat(),
                "delivery_notes": "First delivery",
                "items": [
                    {
                        "purchase_order_line": order["items"][0]["id"],
                        "quantity_received": "4.000",
                        "quantity_rejected": "0",
                        "unit_cost_ugx": "1000.00",
                        "batch_number": "RICE-B1",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        receipt_id = response.data["id"]
        response = self.client.post(
            f"/api/v1/staff/purchasing/goods-received/{receipt_id}/confirm/",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity_on_hand, Decimal("4.000"))
        self.assertEqual(self.item.average_unit_cost_ugx, Decimal("1000.00"))
        item_type_change = self.client.patch(
            f"/api/v1/staff/purchasing/items/{self.item.pk}/",
            {"item_type": PurchasingItem.ItemType.SERVICE},
            format="json",
        )
        self.assertEqual(item_type_change.status_code, 400, item_type_change.data)
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity_on_hand, Decimal("4.000"))
        receipt = GoodsReceipt.objects.get(pk=receipt_id)
        self.assertEqual(receipt.status, GoodsReceipt.Status.CONFIRMED)
        entry = JournalEntry.objects.get(
            source_type=JournalEntry.SourceType.GOODS_RECEIPT,
            source_id=receipt_id,
        )
        totals = entry.lines.aggregate(
            debits=Sum("debit_ugx"),
            credits=Sum("credit_ugx"),
        )
        self.assertEqual(totals["debits"], Decimal("4000.00"))
        self.assertEqual(totals["credits"], Decimal("4000.00"))

    def test_purchasing_item_patch_uploads_and_removes_image_files(self):
        image = SimpleUploadedFile(
            "rice.webp",
            b"webp-image",
            content_type="image/webp",
        )
        self.item.image_url = "https://res.cloudinary.com/test/old-rice.webp"
        self.item.image_public_id = "kalitusi/inventory_items/old-rice"
        self.item.save(update_fields=("image_url", "image_public_id", "updated_at"))
        with (
            patch(
                "purchasing.serializers._upload_cloudinary_image",
                return_value={
                    "secure_url": "https://res.cloudinary.com/test/new-rice.webp",
                    "public_id": "kalitusi/inventory_items/new-rice",
                },
            ) as upload,
            patch("purchasing.serializers._delete_cloudinary_image") as delete,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"/api/v1/staff/purchasing/items/{self.item.pk}/",
                {"image_file": image},
                format="multipart",
            )

        self.assertEqual(response.status_code, 200, response.data)
        self.item.refresh_from_db()
        self.assertEqual(
            self.item.image_url,
            "https://res.cloudinary.com/test/new-rice.webp",
        )
        self.assertEqual(
            self.item.image_public_id,
            "kalitusi/inventory_items/new-rice",
        )
        upload.assert_called_once()
        delete.assert_called_once_with("kalitusi/inventory_items/old-rice")

        with (
            patch("purchasing.serializers._delete_cloudinary_image") as delete,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"/api/v1/staff/purchasing/items/{self.item.pk}/",
                {"remove_image": "true"},
                format="multipart",
            )

        self.assertEqual(response.status_code, 200, response.data)
        self.item.refresh_from_db()
        self.assertEqual(self.item.image_url, "")
        self.assertEqual(self.item.image_public_id, "")
        delete.assert_called_once_with("kalitusi/inventory_items/new-rice")

    def test_inventory_recipe_ingredient_create_uploads_image_file(self):
        image = SimpleUploadedFile(
            "ingredient.webp",
            b"webp-image",
            content_type="image/webp",
        )
        with patch(
            "purchasing.serializers._upload_cloudinary_image",
            return_value={
                "secure_url": "https://res.cloudinary.com/test/ingredient.webp",
                "public_id": "kalitusi/inventory_items/ingredient",
            },
        ) as upload:
            response = self.client.post(
                "/api/v1/staff/purchasing/inventory/recipes/ingredients/",
                {
                    "name": "Image Ingredient",
                    "sku": "IMAGE-INGREDIENT",
                    "category": "Produce",
                    "item_type": "stock",
                    "unit_of_measure": "kg",
                    "reorder_level": "2",
                    "is_active": "true",
                    "image_file": image,
                },
                format="multipart",
            )

        self.assertEqual(response.status_code, 201, response.data)
        item = PurchasingItem.objects.get(pk=response.data["id"])
        self.assertEqual(
            item.image_url,
            "https://res.cloudinary.com/test/ingredient.webp",
        )
        self.assertEqual(
            item.image_public_id,
            "kalitusi/inventory_items/ingredient",
        )
        upload.assert_called_once()

    def test_invoice_payment_and_reversal_preserve_balances(self):
        order = self.order_and_receipt()
        receipt_response = self.client.post(
            "/api/v1/staff/purchasing/goods-received/",
            {
                "purchase_order": order["id"],
                "received_date": date.today().isoformat(),
                "items": [
                    {
                        "purchase_order_line": order["items"][0]["id"],
                        "quantity_received": "2.000",
                        "quantity_rejected": "0",
                        "unit_cost_ugx": "1000.00",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(receipt_response.status_code, 201, receipt_response.data)
        receipt_id = receipt_response.data["id"]
        confirm_response = self.client.post(
            f"/api/v1/staff/purchasing/goods-received/{receipt_id}/confirm/",
            {},
            format="json",
        )
        self.assertEqual(confirm_response.status_code, 200, confirm_response.data)

        invoice_response = self.client.post(
            "/api/v1/staff/purchasing/invoices/",
            {
                "supplier": self.supplier.pk,
                "supplier_invoice_number": "INV-001",
                "purchase_order": order["id"],
                "goods_receipts": [receipt_id],
                "invoice_date": date.today().isoformat(),
                "due_date": (date.today() + timedelta(days=14)).isoformat(),
                "items": [
                    {
                        "item": self.item.pk,
                        "description": "Rice",
                        "quantity": "2",
                        "unit_of_measure": "kg",
                        "unit_price_ugx": "1000",
                        "discount_percent": "0",
                        "tax_percent": "0",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(invoice_response.status_code, 201, invoice_response.data)
        invoice_id = invoice_response.data["id"]
        post_response = self.client.post(
            f"/api/v1/staff/purchasing/invoices/{invoice_id}/post/",
            {},
            format="json",
        )
        self.assertEqual(post_response.status_code, 200, post_response.data)

        cash_finance_account = CashFinanceAccount.objects.create(
            name="Supplier payment cash",
            kind=CashFinanceAccount.AccountKind.CASH,
            finance_account=self.cash_account,
            opening_balance_ugx=Decimal("5000.00"),
        )
        payment_response = self.client.post(
            "/api/v1/staff/purchasing/payments/",
            {
                "supplier": self.supplier.pk,
                "payment_date": date.today().isoformat(),
                "amount_ugx": "1000.00",
                "method": "cash",
                "payment_account": self.cash_account.pk,
                "allocations": [{"invoice": invoice_id, "amount_ugx": "1000.00"}],
            },
            format="json",
        )
        self.assertEqual(payment_response.status_code, 201, payment_response.data)
        payment_id = payment_response.data["id"]
        self.assertEqual(payment_response.data["amount_ugx"], "1000.00")
        self.assertEqual(cash_finance_account.balance_ugx(), Decimal("4000.00"))

        reversal = self.client.post(
            f"/api/v1/staff/purchasing/payments/{payment_id}/reverse/",
            {"reason": "Duplicate bank confirmation"},
            format="json",
        )
        self.assertEqual(reversal.status_code, 200, reversal.data)
        self.assertEqual(cash_finance_account.balance_ugx(), Decimal("5000.00"))
        invoice = SupplierInvoice.objects.get(pk=invoice_id)
        self.assertEqual(invoice.payment_allocations.count(), 1)
        filtered_invoices = self.client.get(
            "/api/v1/staff/purchasing/invoices/?status=unpaid"
        )
        self.assertEqual(filtered_invoices.status_code, 200, filtered_invoices.data)
        self.assertEqual(
            [row["id"] for row in filtered_invoices.data["results"]],
            [invoice_id],
        )
        filtered_payments = self.client.get(
            "/api/v1/staff/purchasing/payments/?status=reversed"
        )
        self.assertEqual(filtered_payments.status_code, 200, filtered_payments.data)
        self.assertEqual(
            [row["id"] for row in filtered_payments.data["results"]],
            [payment_id],
        )

    def test_staff_without_purchasing_role_is_forbidden(self):
        user_model = get_user_model()
        staff = user_model.objects.create_user(
            username="unassigned-staff",
            password="staff-test-password",
            is_staff=True,
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=staff).key}"
        )
        response = self.client.get("/api/v1/staff/purchasing/suppliers/")
        self.assertEqual(response.status_code, 403)

    def test_duplicate_supplier_invoice_number_is_rejected(self):
        payload = {
            "supplier": self.supplier.pk,
            "supplier_invoice_number": "DUP-1",
            "invoice_date": date.today().isoformat(),
            "items": [
                {
                    "item": self.item.pk,
                    "description": "Rice",
                    "quantity": "1",
                    "unit_of_measure": "kg",
                    "unit_price_ugx": "500",
                }
            ],
        }
        first = self.client.post(
            "/api/v1/staff/purchasing/invoices/", payload, format="json"
        )
        second = self.client.post(
            "/api/v1/staff/purchasing/invoices/", payload, format="json"
        )
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(second.status_code, 400)

    def test_service_invoice_posts_to_expense_and_reports_export_all_formats(self):
        service = PurchasingItem.objects.create(
            name="Cleaning service",
            category="Services",
            item_type=PurchasingItem.ItemType.SERVICE,
            unit_of_measure="visit",
        )
        invoice_response = self.client.post(
            "/api/v1/staff/purchasing/invoices/",
            {
                "supplier": self.supplier.pk,
                "supplier_invoice_number": "SERVICE-001",
                "invoice_date": date.today().isoformat(),
                "items": [
                    {
                        "item": service.pk,
                        "description": "Cleaning",
                        "quantity": "1",
                        "unit_of_measure": "visit",
                        "unit_price_ugx": "5000",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(invoice_response.status_code, 201, invoice_response.data)
        invoice_id = invoice_response.data["id"]
        posted = self.client.post(
            f"/api/v1/staff/purchasing/invoices/{invoice_id}/post/",
            {},
            format="json",
        )
        self.assertEqual(posted.status_code, 200, posted.data)
        entry = JournalEntry.objects.get(
            source_type=JournalEntry.SourceType.SUPPLIER_INVOICE,
            source_id=invoice_id,
        )
        self.assertEqual(
            entry.lines.filter(account__account_type=FinanceAccount.AccountType.EXPENSE)
            .aggregate(total=Sum("debit_ugx"))["total"],
            Decimal("5000.00"),
        )

        start = date.today().isoformat()
        end = start
        xlsx = self.client.get(
            f"/api/v1/staff/purchasing/reports/?type=unpaid_invoices&range=custom&start={start}&end={end}&export=xlsx"
        )
        self.assertEqual(xlsx.status_code, 200, xlsx.content)
        self.assertEqual(
            xlsx["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertTrue(xlsx.content.startswith(b"PK"))
        with ZipFile(BytesIO(xlsx.content)) as workbook:
            self.assertIn("xl/worksheets/sheet1.xml", workbook.namelist())
            ElementTree.fromstring(workbook.read("xl/workbook.xml"))
            ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))

        pdf = self.client.get(
            f"/api/v1/staff/purchasing/reports/?type=monthly_spend&range=custom&start={start}&end={end}&export=pdf"
        )
        self.assertEqual(pdf.status_code, 200, pdf.content)
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))

        stock_invoice = self.client.post(
            "/api/v1/staff/purchasing/invoices/",
            {
                "supplier": self.supplier.pk,
                "supplier_invoice_number": "STOCK-NO-RECEIPT",
                "invoice_date": date.today().isoformat(),
                "items": [
                    {
                        "item": self.item.pk,
                        "description": "Rice",
                        "quantity": "1",
                        "unit_of_measure": "kg",
                        "unit_price_ugx": "1000",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(stock_invoice.status_code, 201, stock_invoice.data)
        rejected_post = self.client.post(
            f"/api/v1/staff/purchasing/invoices/{stock_invoice.data['id']}/post/",
            {},
            format="json",
        )
        self.assertEqual(rejected_post.status_code, 400, rejected_post.data)

    def test_rejected_order_can_be_updated_before_resubmission(self):
        order = self.create_order()
        submitted = self.client.post(
            f"/api/v1/staff/purchasing/purchase-orders/{order['id']}/submit/",
            {},
            format="json",
        )
        self.assertEqual(submitted.status_code, 200, submitted.data)
        rejected = self.client.post(
            f"/api/v1/staff/purchasing/purchase-orders/{order['id']}/approve/",
            {"decision": "rejected", "notes": "Correct the delivery location"},
            format="json",
        )
        self.assertEqual(rejected.status_code, 200, rejected.data)

        updated = self.client.patch(
            f"/api/v1/staff/purchasing/purchase-orders/{order['id']}/",
            {"delivery_location": "Updated store"},
            format="json",
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["delivery_location"], "Updated store")

    def test_duplicate_return_lines_are_rejected_and_supplier_credit_is_visible(self):
        order = self.order_and_receipt()
        receipt_response = self.client.post(
            "/api/v1/staff/purchasing/goods-received/",
            {
                "purchase_order": order["id"],
                "received_date": date.today().isoformat(),
                "items": [
                    {
                        "purchase_order_line": order["items"][0]["id"],
                        "quantity_received": "2",
                        "quantity_rejected": "0",
                        "unit_cost_ugx": "1000",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(receipt_response.status_code, 201, receipt_response.data)
        receipt_id = receipt_response.data["id"]
        confirmed = self.client.post(
            f"/api/v1/staff/purchasing/goods-received/{receipt_id}/confirm/",
            {},
            format="json",
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        receipt_line_id = receipt_response.data["items"][0]["id"]

        invoice_response = self.client.post(
            "/api/v1/staff/purchasing/invoices/",
            {
                "supplier": self.supplier.pk,
                "supplier_invoice_number": "INV-RETURN",
                "purchase_order": order["id"],
                "goods_receipts": [receipt_id],
                "invoice_date": date.today().isoformat(),
                "items": [
                    {
                        "item": self.item.pk,
                        "description": "Rice",
                        "quantity": "1",
                        "unit_of_measure": "kg",
                        "unit_price_ugx": "1000",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(invoice_response.status_code, 201, invoice_response.data)
        invoice_id = invoice_response.data["id"]
        posted_invoice = self.client.post(
            f"/api/v1/staff/purchasing/invoices/{invoice_id}/post/",
            {},
            format="json",
        )
        self.assertEqual(posted_invoice.status_code, 200, posted_invoice.data)

        return_payload = {
            "supplier": self.supplier.pk,
            "purchase_order": order["id"],
            "invoice": invoice_id,
            "return_date": date.today().isoformat(),
            "reason": "Damaged stock",
            "items": [
                {"goods_receipt_line": receipt_line_id, "quantity": "1"},
                {"goods_receipt_line": receipt_line_id, "quantity": "1"},
            ],
        }
        duplicate_return = self.client.post(
            "/api/v1/staff/purchasing/returns/",
            return_payload,
            format="json",
        )
        self.assertEqual(duplicate_return.status_code, 400, duplicate_return.data)

        return_payload["items"] = [
            {"goods_receipt_line": receipt_line_id, "quantity": "2"}
        ]
        return_response = self.client.post(
            "/api/v1/staff/purchasing/returns/",
            return_payload,
            format="json",
        )
        self.assertEqual(return_response.status_code, 201, return_response.data)
        posted_return = self.client.post(
            f"/api/v1/staff/purchasing/returns/{return_response.data['id']}/post/",
            {},
            format="json",
        )
        self.assertEqual(posted_return.status_code, 200, posted_return.data)
        invoice = SupplierInvoice.objects.get(pk=invoice_id)
        self.assertEqual(invoice_outstanding(invoice), Decimal("-1000.00"))


class InventoryReportCentreApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="inventory-report-manager",
            password="inventory-report-password",
            is_staff=True,
        )
        self.user.groups.add(Group.objects.get(name="Purchasing Manager"))
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}"
        )
        self.item = PurchasingItem.objects.create(
            name="Report Rice",
            category="Dry goods",
            sku="REPORT-RICE",
            unit_of_measure="kg",
        )
        self.location = InventoryLocation.objects.create(
            name="Report Store",
            code="REPORT-STORE",
        )

    def test_valuation_and_drilldown_use_stock_movement_ledger(self):
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal("10"),
            unit_cost_ugx=Decimal("1000"),
            actor=self.user,
            source_type="test",
            source_id="opening",
        )
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.ISSUE,
            quantity_out=Decimal("2"),
            unit_cost_ugx=Decimal("1000"),
            actor=self.user,
            source_type="test",
            source_id="issue",
        )
        today = date.today().isoformat()
        response = self.client.get(
            "/api/v1/staff/purchasing/inventory/reports/",
            {
                "report": "stock_valuation",
                "range": "custom",
                "start": today,
                "end": today,
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        row = response.data["rows"][0]
        self.assertEqual(Decimal(str(row["quantity"])), Decimal("8"))
        self.assertEqual(Decimal(str(row["value"])), Decimal("8000"))

        transactions = self.client.get(
            "/api/v1/staff/purchasing/inventory/report-transactions/",
            {
                "report": "stock_valuation",
                "range": "custom",
                "start": today,
                "end": today,
                "item_id": self.item.pk,
            },
        )
        self.assertEqual(transactions.status_code, 200, transactions.data)
        self.assertEqual(transactions.data["count"], 2)

    def test_report_filters_and_excel_export(self):
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal("3"),
            unit_cost_ugx=Decimal("750"),
            actor=self.user,
        )
        today = date.today().isoformat()
        response = self.client.get(
            "/api/v1/staff/purchasing/inventory/reports/",
            {
                "report": "stock_valuation",
                "range": "custom",
                "start": today,
                "end": today,
                "product": self.item.pk,
                "location": self.location.pk,
                "export": "xlsx",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_profitability_uses_sales_and_product_linked_ledger_cogs(self):
        category = Category.objects.create(name="Report Menu")
        product = Product.objects.create(
            name="Report Meal",
            category=category,
            price_ugx=5000,
            track_stock=True,
        )
        order = Order.objects.create(
            order_type=Order.OrderType.DINE_IN,
            location="Table 1",
            guest_name="Report Guest",
            phone="+256700000000",
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            unit_price_ugx=5000,
            quantity=2,
            line_total_ugx=10000,
        )
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal("2"),
            unit_cost_ugx=Decimal("2500"),
            actor=self.user,
            source_type="test",
            source_id="profitability-opening",
        )
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.SALES,
            quantity_out=Decimal("2"),
            unit_cost_ugx=Decimal("2500"),
            actor=self.user,
            source_type="order",
            source_id=str(order.id),
            consumed_product=product,
        )

        today = date.today().isoformat()
        response = self.client.get(
            "/api/v1/staff/purchasing/inventory/reports/",
            {
                "report": "product_profitability",
                "range": "custom",
                "start": today,
                "end": today,
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        row = response.data["rows"][0]
        self.assertEqual(row["product"], product.name)
        self.assertEqual(Decimal(str(row["revenue"])), Decimal("10000"))
        self.assertEqual(Decimal(str(row["cogs"])), Decimal("5000"))
        self.assertEqual(Decimal(str(row["gross_profit"])), Decimal("5000"))

    def test_inventory_report_centre_supports_all_report_types(self):
        category = Category.objects.create(name="All Reports Menu")
        product = Product.objects.create(
            name="All Reports Meal",
            category=category,
            price_ugx=6000,
            track_stock=True,
        )
        order = Order.objects.create(
            order_type=Order.OrderType.DINE_IN,
            location="Table 2",
            guest_name="Report Guest",
            phone="+256700000001",
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            unit_price_ugx=6000,
            quantity=1,
            line_total_ugx=6000,
        )
        self.item.reorder_level = Decimal("30")
        self.item.save(update_fields=("reorder_level",))
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal("20"),
            unit_cost_ugx=Decimal("1000"),
            actor=self.user,
        )
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.SALES,
            quantity_out=Decimal("1"),
            unit_cost_ugx=Decimal("1000"),
            actor=self.user,
            source_type="order",
            source_id=str(order.id),
            consumed_product=product,
        )
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.LOSS,
            quantity_out=Decimal("1"),
            unit_cost_ugx=Decimal("1000"),
            actor=self.user,
            source_type="stock_loss",
        )
        InventoryStockBatch.objects.create(
            item=self.item,
            location=self.location,
            batch_number="REPORT-BATCH",
            expiry_date=date.today(),
            quantity_remaining=Decimal("3"),
            unit_cost_ugx=Decimal("1000"),
            supplier=None,
        )
        StockAdjustmentRecord.objects.create(
            item=self.item,
            location=self.location,
            system_quantity=Decimal("18"),
            actual_quantity=Decimal("17"),
            difference=Decimal("-1"),
            reason="physical_count",
            adjusted_by=self.user,
            approved_by=self.user,
        )

        today = date.today().isoformat()
        report_types = (
            "stock_valuation",
            "stock_in",
            "stock_out",
            "stock_loss",
            "low_stock",
            "expiry",
            "stock_movements",
            "stocktaking_variance",
            "cogs",
            "ingredient_consumption",
            "product_profitability",
        )
        for report_type in report_types:
            response = self.client.get(
                "/api/v1/staff/purchasing/inventory/reports/",
                {
                    "report": report_type,
                    "range": "custom",
                    "start": today,
                    "end": today,
                },
            )
            self.assertEqual(response.status_code, 200, (report_type, response.data))
            self.assertIn("columns", response.data)
            self.assertIn("summary", response.data)


class StaffPOSApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="pos-cashier",
            password="pos-cashier-password",
            is_staff=True,
        )
        self.user.groups.add(Group.objects.get(name="Cashier"))
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}"
        )
        self.category = Category.objects.create(name="POS Menu")
        self.product = Product.objects.create(
            name="POS Tea",
            category=self.category,
            price_ugx=3000,
            track_stock=True,
            stock_deduction_stage="confirmed",
        )
        self.item = PurchasingItem.objects.create(
            name="POS Tea Stock",
            sku="POS-TEA-STOCK",
            linked_menu_product=self.product,
            unit_of_measure="each",
            average_unit_cost_ugx=Decimal("500"),
        )
        self.location = InventoryLocation.objects.create(
            name="Main Store",
            code="MAIN",
        )
        finance_settings = PurchasingSettings.objects.get(pk=1)
        CashFinanceAccount.objects.create(
            name="POS Cash",
            kind=CashFinanceAccount.AccountKind.CASH,
            finance_account=finance_settings.cash_account,
        )
        CashFinanceAccount.objects.create(
            name="POS Bank",
            kind=CashFinanceAccount.AccountKind.BANK,
            finance_account=finance_settings.bank_account,
        )
        CashFinanceAccount.objects.create(
            name="POS Mobile Money",
            kind=CashFinanceAccount.AccountKind.MOBILE_MONEY,
            finance_account=finance_settings.bank_account,
        )
        post_inventory_movement(
            item=self.item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal("10"),
            unit_cost_ugx=Decimal("500"),
            actor=self.user,
            source_type="test",
            source_id="pos-opening",
        )

    def test_cashier_can_checkout_products_and_post_stock_movement(self):
        catalog = self.client.get("/api/v1/staff/pos/catalog/")
        self.assertEqual(catalog.status_code, 200, catalog.data)
        self.assertEqual(catalog.data["products"][0]["id"], self.product.pk)
        self.assertEqual(
            self.client.get("/api/v1/staff/reservations/").status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/v1/staff/lodges/").status_code, 200)
        self.assertEqual(
            self.client.post("/api/v1/staff/lodges/", {}, format="json").status_code,
            403,
        )

        response = self.client.post(
            "/api/v1/staff/pos/checkout/",
            {
                "guest_name": "Walk-in guest",
                "payment_method": "mobile_money",
                "transaction_reference": "MOMO-POS-001",
                "items": [{"product": self.product.slug, "quantity": 2}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["order"]["status"], Order.Status.COMPLETED)
        self.assertEqual(
            response.data["order"]["payment_status"], Order.PaymentStatus.PAID
        )
        self.assertEqual(response.data["order"]["total_ugx"], 6000)
        self.assertEqual(response.data["payment"]["method"], "mobile_money")
        self.assertEqual(
            response.data["payment"]["transaction_reference"], "MOMO-POS-001"
        )
        movement = InventoryStockMovement.objects.get(
            source_type="order",
            source_id=str(response.data["order"]["id"]),
            movement_type=InventoryStockMovement.MovementType.SALES,
        )
        self.assertEqual(movement.quantity_out, Decimal("2"))
        balance = InventoryStockBalance.objects.get(
            item=self.item,
            location=self.location,
        )
        self.assertEqual(balance.quantity_on_hand, Decimal("8"))

    def test_cashier_can_manage_reservations_and_download_payment_receipts(self):
        lodge = Lodge.objects.create(name="POS Test Lodge")
        check_in = date.today() + timedelta(days=1)
        reservation_response = self.client.post(
            "/api/v1/staff/reservations/",
            {
                "lodge": lodge.pk,
                "guest_name": "Counter guest",
                "phone": "256700000001",
                "check_in": check_in.isoformat(),
                "check_out": (check_in + timedelta(days=1)).isoformat(),
                "adults": 1,
                "children": 0,
                "total_due_ugx": 50000,
            },
            format="json",
        )
        self.assertEqual(
            reservation_response.status_code,
            201,
            reservation_response.data,
        )
        reservation_id = reservation_response.data["id"]

        payment_response = self.client.post(
            "/api/v1/staff/payments/",
            {
                "reservation_id": reservation_id,
                "amount_ugx": 50000,
                "method": "cash",
                "transaction_reference": "POS-RESERVATION-CASH-001",
            },
            format="json",
        )
        self.assertEqual(payment_response.status_code, 201, payment_response.data)
        receipt_download = self.client.get(
            f"/api/v1/staff/payment-receipts/{payment_response.data['id']}/download/"
        )
        self.assertEqual(receipt_download.status_code, 200)
        self.assertEqual(receipt_download["Content-Type"], "application/pdf")

    def test_pos_access_is_required_and_checkout_rolls_back_on_stock_failure(self):
        other_user = get_user_model().objects.create_user(
            username="unassigned-pos-staff",
            password="unassigned-pos-password",
            is_staff=True,
        )
        other_client = APIClient()
        other_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=other_user).key}"
        )
        self.assertEqual(
            other_client.get("/api/v1/staff/pos/catalog/").status_code,
            403,
        )
        self.assertEqual(other_client.get("/api/v1/staff/products/").status_code, 403)

        invalid_payment = self.client.post(
            "/api/v1/staff/payments/",
            {
                "reservation_id": 1,
                "amount_ugx": 1000,
                "method": "bank_transfer",
                "transaction_reference": "BANK-POS-001",
            },
            format="json",
        )
        self.assertEqual(invalid_payment.status_code, 400, invalid_payment.data)
        self.assertIn("method", invalid_payment.data)

        response = self.client.post(
            "/api/v1/staff/pos/checkout/",
            {
                "payment_method": "cash",
                "items": [{"product": self.product.slug, "quantity": 99}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Order.objects.filter(location="Counter").exists())
        self.assertFalse(Payment.objects.filter(order__location="Counter").exists())

    def test_tracked_products_must_be_linked_to_inventory_before_sale(self):
        unlinked = Product.objects.create(
            name="Unlinked POS Product",
            category=self.category,
            price_ugx=2000,
            track_stock=True,
        )
        response = self.client.post(
            "/api/v1/staff/pos/checkout/",
            {
                "payment_method": "cash",
                "items": [{"product": unlinked.slug, "quantity": 1}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("inventory", response.data)
        self.assertFalse(Order.objects.filter(location="Counter").exists())


class InventoryRecipeManagementApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="recipe-manager",
            password="recipe-manager-password",
            is_staff=True,
        )
        purchasing_manager = Group.objects.get(name="Purchasing Manager")
        self.user.groups.add(purchasing_manager)
        StaffRolePageGrant.objects.get_or_create(
            group=purchasing_manager,
            page_id="orders",
        )
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}"
        )
        self.category = Category.objects.create(name="Recipe Test Menu")
        self.product = Product.objects.create(
            name="Egg Rolex",
            category=self.category,
            price_ugx=5000,
            product_type=Product.ProductType.COMPOSITE,
            track_stock=True,
            recipe_enabled=True,
            stock_deduction_stage="confirmed",
        )
        self.location, _ = InventoryLocation.objects.get_or_create(
            code="MAIN",
            defaults={"name": "Main Store", "location_type": "store"},
        )
        self.eggs = self.make_item("Eggs", "piece", "300")
        self.chapatti = self.make_item("Chapatti", "piece", "1000")
        self.tomatoes = self.make_item("Tomatoes", "g", "4")
        self.onions = self.make_item("Onions", "g", "6")
        for item in (self.eggs, self.chapatti, self.tomatoes, self.onions):
            self.add_stock(item, "500", item.average_unit_cost_ugx)

    def superuser_client(self):
        user = get_user_model().objects.create_superuser(
            username="recipe-superuser",
            email="recipe-superuser@example.com",
            password="recipe-superuser-password",
        )
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}"
        )
        return client

    def make_item(self, name, unit, cost):
        return PurchasingItem.objects.create(
            name=name,
            category="Ingredients",
            unit_of_measure=unit,
            average_unit_cost_ugx=Decimal(cost),
        )

    def add_stock(self, item, quantity, unit_cost):
        post_inventory_movement(
            item=item,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal(quantity),
            unit_cost_ugx=Decimal(unit_cost),
            actor=self.user,
            source_type="recipe-test",
            source_id=f"opening-{item.pk}-{quantity}-{unit_cost}",
        )

    def recipe_payload(self, **overrides):
        payload = {
            "product": self.product.pk,
            "name": "Egg Rolex",
            "code": "EGG-ROLEX",
            "description": "Egg and vegetable chapatti wrap",
            "serving_size": "1",
            "preparation_time_minutes": 8,
            "other_cost_ugx": "300",
            "preparation_instructions": "Cook the egg and wrap with vegetables.",
            "auto_unavailable_when_insufficient": True,
            "ingredients": [
                {"item": self.eggs.pk, "quantity": "2", "unit": "piece"},
                {"item": self.chapatti.pk, "quantity": "1", "unit": "piece"},
                {"item": self.tomatoes.pk, "quantity": "100", "unit": "g"},
                {"item": self.onions.pk, "quantity": "30", "unit": "g"},
            ],
        }
        payload.update(overrides)
        return payload

    def save_recipe(self, payload=None):
        return self.client.post(
            "/api/v1/staff/purchasing/inventory/recipes/",
            payload or self.recipe_payload(),
            format="json",
        )

    def test_ingredient_picker_is_lightweight_and_searchable(self):
        response = self.client.get(
            "/api/v1/staff/purchasing/inventory/recipes/ingredients/",
            {"picker": "true", "q": "Egg"},
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["id"], self.eggs.pk)
        self.assertEqual(
            set(response.data[0]),
            {"id", "name", "sku", "category", "quantity", "unit", "status"},
        )

        selected = self.client.get(
            "/api/v1/staff/purchasing/inventory/recipes/ingredients/",
            {"picker": "true", "ids": str(self.chapatti.pk)},
        )
        self.assertEqual(selected.status_code, 200, selected.data)
        self.assertEqual([row["id"] for row in selected.data], [self.chapatti.pk])

    def test_ingredient_creation_posts_opening_quantity_and_unit_cost(self):
        response = self.client.post(
            "/api/v1/staff/purchasing/inventory/recipes/ingredients/",
            {
                "name": "Butter",
                "category": "Dairy",
                "item_type": "stock",
                "unit_of_measure": "kg",
                "opening_quantity": "3.500",
                "opening_unit_cost_ugx": "1250.00",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        item = PurchasingItem.objects.get(pk=response.data["id"])
        balance = InventoryStockBalance.objects.get(item=item, location=self.location)
        movement = InventoryStockMovement.objects.get(item=item)
        self.assertEqual(item.quantity_on_hand, Decimal("3.500"))
        self.assertEqual(item.average_unit_cost_ugx, Decimal("1250.00"))
        self.assertEqual(balance.quantity_on_hand, Decimal("3.500"))
        self.assertEqual(
            movement.movement_type,
            InventoryStockMovement.MovementType.OPENING,
        )
        self.assertEqual(movement.unit_cost_ugx, Decimal("1250.00"))

    def test_ingredient_creation_rejects_invalid_opening_quantity(self):
        response = self.client.post(
            "/api/v1/staff/purchasing/inventory/recipes/ingredients/",
            {
                "name": "Invalid Opening Stock",
                "category": "Dairy",
                "item_type": "stock",
                "unit_of_measure": "kg",
                "opening_quantity": "0",
                "opening_unit_cost_ugx": "1250.00",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(
            PurchasingItem.objects.filter(name="Invalid Opening Stock").exists()
        )

    def test_only_superuser_can_remove_an_ingredient_from_active_inventory(self):
        response = self.client.delete(
            f"/api/v1/staff/purchasing/items/{self.eggs.pk}/"
        )

        self.assertEqual(response.status_code, 403, response.data)
        self.eggs.refresh_from_db()
        self.assertTrue(self.eggs.is_active)

    def test_superuser_can_remove_unused_zero_stock_ingredient_and_keep_history(self):
        self.eggs.quantity_on_hand = Decimal("0")
        self.eggs.save(update_fields=("quantity_on_hand",))
        InventoryStockBalance.objects.filter(item=self.eggs).update(
            quantity_on_hand=Decimal("0")
        )

        response = self.superuser_client().delete(
            f"/api/v1/staff/purchasing/items/{self.eggs.pk}/"
        )

        self.assertEqual(response.status_code, 204, response.data)
        self.eggs.refresh_from_db()
        self.assertFalse(self.eggs.is_active)
        self.assertTrue(InventoryStockMovement.objects.filter(item=self.eggs).exists())

    def test_superuser_can_remove_an_ingredient_with_stock_used_by_an_active_recipe(self):
        recipe_response = self.save_recipe()
        self.assertEqual(recipe_response.status_code, 201, recipe_response.data)
        recipe = Recipe.objects.get(pk=recipe_response.data["id"])
        stock_quantity = self.eggs.quantity_on_hand

        response = self.superuser_client().delete(
            f"/api/v1/staff/purchasing/items/{self.eggs.pk}/"
        )

        self.assertEqual(response.status_code, 204, response.data)
        self.eggs.refresh_from_db()
        self.assertFalse(self.eggs.is_active)
        self.assertEqual(self.eggs.quantity_on_hand, stock_quantity)
        self.assertTrue(
            RecipeIngredient.objects.filter(
                recipe=recipe,
                item=self.eggs,
            ).exists()
        )

    def test_recipe_cost_history_dashboard_and_validation_use_inventory_records(self):
        response = self.save_recipe()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["total_cost_ugx"], "2480.00")
        recipe = Recipe.objects.get(pk=response.data["id"])
        self.assertEqual(recipe.versions.count(), 1)

        updated = self.client.patch(
            f"/api/v1/staff/purchasing/inventory/recipes/{recipe.pk}/",
            {"other_cost_ugx": "500", "preparation_instructions": "Updated steps"},
            format="json",
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        recipe.refresh_from_db()
        self.assertEqual(recipe.versions.count(), 2)
        self.assertEqual(recipe.versions.get(version=1).snapshot["total_cost_ugx"], "2480.00")

        order = self.create_order()
        accepted = self.update_order(order, Order.Status.ACCEPTED)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        historical_movement = InventoryStockMovement.objects.get(
            item=self.eggs,
            source_type="order",
            source_id=str(order.pk),
            consumed_product=self.product,
        )
        historical_unit_cost = historical_movement.unit_cost_ugx
        self.add_stock(self.eggs, "500", "500")
        current = self.client.get(
            "/api/v1/staff/purchasing/inventory/recipes/",
            {"product": self.product.pk},
        )
        self.assertEqual(current.status_code, 200, current.data)
        self.assertEqual(current.data[0]["total_cost_ugx"], "2881.20")
        historical_movement.refresh_from_db()
        self.assertEqual(historical_movement.unit_cost_ugx, historical_unit_cost)
        self.assertGreaterEqual(RecipeCostHistory.objects.filter(recipe=recipe).count(), 2)

        dashboard = self.client.get(
            "/api/v1/staff/purchasing/inventory/recipes/dashboard/"
        )
        self.assertEqual(dashboard.status_code, 200, dashboard.data)
        self.assertEqual(dashboard.data["total_recipes"], 1)
        self.assertEqual(dashboard.data["unconfigured_products"], 0)
        self.assertIn("replenishment_items", dashboard.data)

        invalid = self.save_recipe(
            self.recipe_payload(
                ingredients=[
                    {"item": self.eggs.pk, "quantity": "1", "unit": "piece"},
                    {"item": self.eggs.pk, "quantity": "2", "unit": "piece"},
                ]
            )
        )
        self.assertEqual(invalid.status_code, 400, invalid.data)

    def test_saving_recipe_enables_product_and_deducts_when_order_is_prepared(self):
        self.product.recipe_enabled = False
        self.product.stock_deduction_stage = "completed"
        self.product.save(update_fields=("recipe_enabled", "stock_deduction_stage"))

        saved = self.save_recipe(
            self.recipe_payload(stock_deduction_stage="prepared")
        )

        self.assertEqual(saved.status_code, 201, saved.data)
        self.product.refresh_from_db()
        self.assertTrue(self.product.recipe_enabled)
        self.assertEqual(self.product.stock_deduction_stage, "prepared")

        order = self.create_order()
        accepted = self.update_order(order, Order.Status.ACCEPTED)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        preparing = self.update_order(order, Order.Status.PREPARING)
        self.assertEqual(preparing.status_code, 200, preparing.data)
        self.assertEqual(
            InventoryStockBalance.objects.get(
                item=self.eggs, location=self.location
            ).quantity_on_hand,
            Decimal("500"),
        )

        ready = self.update_order(order, Order.Status.READY)
        self.assertEqual(ready.status_code, 200, ready.data)
        self.assertEqual(
            InventoryStockBalance.objects.get(
                item=self.eggs, location=self.location
            ).quantity_on_hand,
            Decimal("494"),
        )

    def create_order(self):
        order = Order.objects.create(
            order_type=Order.OrderType.DINE_IN,
            location="Restaurant",
            guest_name="Recipe Test Guest",
            phone="+256700000000",
            total_ugx=15000,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=self.product.price_ugx,
            quantity=3,
            line_total_ugx=15000,
        )
        return order

    def update_order(self, order, status_value, reason=""):
        return self.client.patch(
            f"/api/v1/staff/orders/{order.pk}/",
            {"status": status_value, "cancellation_reason": reason},
            format="json",
        )

    def test_order_deducts_recipe_quantities_once_and_preparation_cancellation_records_wastage(self):
        saved = self.save_recipe()
        self.assertEqual(saved.status_code, 201, saved.data)
        self.location.code = "LEGACY-MAIN"
        self.location.save(update_fields=("code",))
        order = self.create_order()
        accepted = self.update_order(order, Order.Status.ACCEPTED)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.location.refresh_from_db()
        self.assertEqual(self.location.code, "MAIN")
        for item, expected in (
            (self.eggs, Decimal("494")),
            (self.chapatti, Decimal("497")),
            (self.tomatoes, Decimal("200")),
            (self.onions, Decimal("410")),
        ):
            balance = InventoryStockBalance.objects.get(
                item=item, location=self.location
            )
            self.assertEqual(balance.quantity_on_hand, expected)

        repeated = self.update_order(order, Order.Status.ACCEPTED)
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(
            InventoryStockBalance.objects.get(
                item=self.eggs, location=self.location
            ).quantity_on_hand,
            Decimal("494"),
        )

        preparing = self.update_order(order, Order.Status.PREPARING)
        self.assertEqual(preparing.status_code, 200, preparing.data)
        cancelled = self.update_order(order, Order.Status.CANCELLED, "Guest cancelled")
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        movements = InventoryStockMovement.objects.filter(
            source_type__in=("order", "order_cancellation"),
            source_id=str(order.pk),
        )
        self.assertEqual(
            movements.filter(movement_type=InventoryStockMovement.MovementType.REVERSAL).count(),
            4,
        )
        self.assertEqual(
            movements.filter(movement_type=InventoryStockMovement.MovementType.WASTAGE).count(),
            4,
        )
        self.assertEqual(
            InventoryStockBalance.objects.get(
                item=self.eggs, location=self.location
            ).quantity_on_hand,
            Decimal("494"),
        )

    def test_unprepared_cancel_restores_stock_and_insufficient_recipe_disables_sales(self):
        saved = self.save_recipe()
        self.assertEqual(saved.status_code, 201, saved.data)
        post_inventory_movement(
            item=self.eggs,
            location=self.location,
            movement_type=InventoryStockMovement.MovementType.ISSUE,
            quantity_out=Decimal("499"),
            unit_cost_ugx=self.eggs.average_unit_cost_ugx,
            actor=self.user,
            source_type="recipe-test",
            source_id="short-eggs",
        )
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_available)

        order = self.create_order()
        accepted = self.update_order(order, Order.Status.ACCEPTED)
        self.assertEqual(accepted.status_code, 400, accepted.data)

        self.add_stock(self.eggs, "1000", "300")
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_available)

        self.product.is_available = True
        self.product.save(update_fields=("is_available",))
        order = self.create_order()
        accepted = self.update_order(order, Order.Status.ACCEPTED)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        cancelled = self.update_order(order, Order.Status.CANCELLED, "Not prepared")
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        self.assertEqual(
            InventoryStockMovement.objects.filter(
                source_type="order_cancellation",
                source_id=str(order.pk),
                movement_type=InventoryStockMovement.MovementType.REVERSAL,
            ).count(),
            4,
        )
        self.assertFalse(
            InventoryStockMovement.objects.filter(
                source_type="order_cancellation",
                source_id=str(order.pk),
                movement_type=InventoryStockMovement.MovementType.WASTAGE,
            ).exists()
        )

    def test_ingredient_usage_and_recipe_exports_use_movement_history(self):
        saved = self.save_recipe()
        self.assertEqual(saved.status_code, 201, saved.data)
        order = self.create_order()
        accepted = self.update_order(order, Order.Status.ACCEPTED)
        self.assertEqual(accepted.status_code, 200, accepted.data)

        ingredient_rows = self.client.get(
            "/api/v1/staff/purchasing/inventory/recipes/ingredients/",
            {"q": "Eggs"},
        )
        self.assertEqual(ingredient_rows.status_code, 200, ingredient_rows.data)
        self.assertEqual(len(ingredient_rows.data), 1)
        self.assertEqual(ingredient_rows.data[0]["used_in"][0]["product"], "Egg Rolex")

        report = self.client.get(
            "/api/v1/staff/purchasing/inventory/recipes/reports/",
            {"report": "ingredient_consumption", "range": "custom", "start": date.today().isoformat(), "end": date.today().isoformat()},
        )
        self.assertEqual(report.status_code, 200, report.data)
        self.assertIn("rows", report.data)
        export = self.client.get(
            "/api/v1/staff/purchasing/inventory/recipes/reports/",
            {"report": "costing", "export": "xlsx"},
        )
        self.assertEqual(export.status_code, 200)
        self.assertIn(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            export["Content-Type"],
        )


class FinanceAccountingWorkspaceApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="finance-manager",
            password="finance-password",
            is_staff=True,
        )
        self.user.groups.add(Group.objects.get(name="Purchasing Manager"))
        StaffRolePageGrant.objects.get_or_create(
            group=Group.objects.get(name="Purchasing Manager"),
            page_id="finance",
        )
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}"
        )

    def test_finance_overview_returns_summary(self):
        response = self.client.get(
            "/api/v1/staff/purchasing/finance/overview/"
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("cards", response.data)
        self.assertIn("chart", response.data)

    def test_finance_overview_calculates_supplier_payables(self):
        supplier = Supplier.objects.create(
            name="Finance overview supplier",
            created_by=self.user,
        )
        invoice = SupplierInvoice.objects.create(
            supplier=supplier,
            supplier_invoice_number="FIN-OVERVIEW-001",
            invoice_date=date.today(),
            total_ugx=Decimal("1000.00"),
            status=SupplierInvoice.Status.PARTIALLY_PAID,
        )
        cash_account = FinanceAccount.objects.get(code="1000")
        active_payment = SupplierPayment.objects.create(
            supplier=supplier,
            amount_ugx=Decimal("250.00"),
            method=SupplierPayment.Method.CASH,
            payment_account=cash_account,
            recorded_by=self.user,
        )
        PaymentAllocation.objects.create(
            payment=active_payment,
            invoice=invoice,
            amount_ugx=Decimal("250.00"),
        )
        reversed_payment = SupplierPayment.objects.create(
            supplier=supplier,
            amount_ugx=Decimal("100.00"),
            method=SupplierPayment.Method.CASH,
            payment_account=cash_account,
            recorded_by=self.user,
            reversed_at=timezone.now(),
            reversed_by=self.user,
        )
        PaymentAllocation.objects.create(
            payment=reversed_payment,
            invoice=invoice,
            amount_ugx=Decimal("100.00"),
        )

        response = self.client.get(
            "/api/v1/staff/purchasing/finance/overview/"
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            Decimal(response.data["cards"]["accounts_payable"]),
            Decimal("750.00"),
        )

    def test_manual_journal_transaction_is_balanced_and_reported(self):
        cash = FinanceAccount.objects.get(code="1000")
        expense = FinanceAccount.objects.get(code="5000")
        cash_finance_account = CashFinanceAccount.objects.create(
            name="Manual expense cash",
            kind=CashFinanceAccount.AccountKind.CASH,
            finance_account=cash,
            opening_balance_ugx=Decimal("500000.00"),
        )
        response = self.client.post(
            "/api/v1/staff/purchasing/finance/transactions/",
            {
                "idempotency_key": "finance-test-transaction-1",
                "transaction_date": date.today().isoformat(),
                "description": "Electricity bill",
                "category": "Utilities",
                "amount_ugx": "125000.00",
                "payment_method": "cash",
                "debit_account_id": expense.pk,
                "credit_account_id": cash.pk,
                "cash_account_id": cash_finance_account.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        entry = JournalEntry.objects.get(reference=response.data["journal_reference"])
        totals = entry.lines.aggregate(
            debit=Sum("debit_ugx"),
            credit=Sum("credit_ugx"),
        )
        self.assertEqual(totals["debit"], Decimal("125000.00"))
        self.assertEqual(totals["credit"], Decimal("125000.00"))
        self.assertEqual(
            cash_finance_account.balance_ugx(),
            Decimal("375000.00"),
        )
        self.assertEqual(
            CashFinanceTransaction.objects.filter(
                idempotency_key=f"manual-finance:{response.data['id']}"
            ).count(),
            1,
        )

        repeated = self.client.post(
            "/api/v1/staff/purchasing/finance/transactions/",
            {
                "idempotency_key": "finance-test-transaction-1",
            },
            format="json",
        )
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(
            JournalEntry.objects.filter(reference=response.data["journal_reference"]).count(),
            1,
        )
        self.assertEqual(
            cash_finance_account.balance_ugx(),
            Decimal("375000.00"),
        )

        trial = self.client.get(
            "/api/v1/staff/purchasing/finance/reports/",
            {"report": "trial_balance"},
        )
        self.assertEqual(trial.status_code, 200, trial.data)
        self.assertEqual(
            Decimal(trial.data["total_debit"]),
            Decimal(trial.data["total_credit"]),
        )

    def test_liability_payment_reduces_the_selected_cash_account(self):
        cash_account = CashFinanceAccount.objects.create(
            name="Liability payment cash",
            kind=CashFinanceAccount.AccountKind.CASH,
            finance_account=FinanceAccount.objects.get(code="1000"),
            opening_balance_ugx=Decimal("50000.00"),
        )
        liability = BusinessLiability.objects.create(
            kind=BusinessLiability.LiabilityKind.OTHER,
            name="Equipment loan",
            lender_or_payee="Equipment lender",
            principal_ugx=Decimal("50000.00"),
            liability_account=FinanceAccount.objects.get(code="2100"),
            created_by=self.user,
        )

        response = self.client.post(
            f"/api/v1/staff/purchasing/finance/liabilities/{liability.pk}/payments/",
            {
                "amount_ugx": "15000.00",
                "principal_ugx": "15000.00",
                "interest_ugx": "0.00",
                "payment_date": date.today().isoformat(),
                "cash_account_id": cash_account.pk,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(cash_account.balance_ugx(), Decimal("35000.00"))

    def test_monthly_payroll_preview_uses_attendance_and_posts_auditable_snapshot(self):
        employee = FinanceEmployee.objects.create(
            name="Monthly Cook",
            employee_number="PAY-MONTHLY-001",
            basic_salary_ugx=Decimal("600000.00"),
            pay_basis=FinanceEmployee.PayBasis.MONTHLY,
            scheduled_weekdays=[0, 1, 2, 3, 4, 5, 6],
        )
        for day in range(1, 31):
            response = self.client.post(
                "/api/v1/staff/purchasing/finance/payroll/attendance/",
                {
                    "date": f"2026-04-{day:02d}",
                    "entries": [{
                        "employee_id": employee.pk,
                        "status": "absent" if day == 1 else "present",
                        "worked_hours": (
                            "0" if day == 1 else
                            "6" if day == 2 else
                            "10" if day == 3 else
                            "8"
                        ),
                        "note": "Recorded for payroll test",
                    }],
                },
                format="json",
            )
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(PayrollAttendance.objects.count(), 30)
        self.assertEqual(PayrollAttendanceAudit.objects.count(), 30)

        preview = self.client.post(
            "/api/v1/staff/purchasing/finance/payroll/preview/",
            {
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "employee_ids": [employee.pk],
            },
            format="json",
        )
        self.assertEqual(preview.status_code, 200, preview.data)
        line = preview.data["lines"][0]
        self.assertEqual(line["daily_rate_ugx"], "20000.00")
        self.assertEqual(line["hourly_rate_ugx"], "2500.00")
        self.assertEqual(line["missed_day_deduction_ugx"], "20000.00")
        self.assertEqual(line["short_hours_deduction_ugx"], "5000.00")
        self.assertEqual(line["overtime_ugx"], "5000.00")
        self.assertEqual(line["net_salary_ugx"], "580000.00")

        first_correction = self.client.post(
            "/api/v1/staff/purchasing/finance/payroll/attendance/",
            {
                "date": "2026-04-02",
                "entries": [{
                    "employee_id": employee.pk,
                    "status": "present",
                    "worked_hours": "7",
                    "note": "Corrected before approval",
                    "reason": "Confirmed against the time sheet.",
                }],
            },
            format="json",
        )
        self.assertEqual(first_correction.status_code, 200, first_correction.data)
        expense = FinanceAccount.objects.get(code="5000")
        liability = FinanceAccount.objects.filter(
            account_type=FinanceAccount.AccountType.LIABILITY
        ).first()
        stale_approval = self.client.post(
            "/api/v1/staff/purchasing/finance/payroll/",
            {
                "name": "April payroll",
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "employee_ids": [employee.pk],
                "salary_expense_account_id": expense.pk,
                "salary_liability_account_id": liability.pk,
                "preview_hash": preview.data["preview_hash"],
            },
            format="json",
        )
        self.assertEqual(stale_approval.status_code, 400, stale_approval.data)

        preview = self.client.post(
            "/api/v1/staff/purchasing/finance/payroll/preview/",
            {
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "employee_ids": [employee.pk],
            },
            format="json",
        )
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["lines"][0]["net_salary_ugx"], "582500.00")
        approved = self.client.post(
            "/api/v1/staff/purchasing/finance/payroll/",
            {
                "name": "April payroll",
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "employee_ids": [employee.pk],
                "salary_expense_account_id": expense.pk,
                "salary_liability_account_id": liability.pk,
                "preview_hash": preview.data["preview_hash"],
            },
            format="json",
        )
        self.assertEqual(approved.status_code, 201, approved.data)
        self.assertEqual(approved.data["gross_ugx"], "582500.00")
        payroll_line = PayrollLine.objects.get(employee=employee)
        self.assertEqual(payroll_line.net_salary_ugx, Decimal("582500.00"))
        self.assertEqual(payroll_line.calculation_snapshot["missed_days"], 1)
        self.assertEqual(len(payroll_line.calculation_snapshot["attendance"]), 30)
        journal = JournalEntry.objects.get(reference=approved.data["journal_reference"])
        self.assertEqual(
            journal.lines.aggregate(total=Sum("debit_ugx"))["total"],
            Decimal("582500.00"),
        )

        corrected_attendance = self.client.post(
            "/api/v1/staff/purchasing/finance/payroll/attendance/",
            {
                "date": "2026-04-02",
                "entries": [{
                    "employee_id": employee.pk,
                    "status": "present",
                    "worked_hours": "6",
                    "note": "Changed after approval",
                    "reason": "Corrected against the signed time sheet.",
                }],
            },
            format="json",
        )
        self.assertEqual(corrected_attendance.status_code, 200, corrected_attendance.data)
        payroll_line.refresh_from_db()
        self.assertEqual(payroll_line.net_salary_ugx, Decimal("582500.00"))
        self.assertEqual(
            PayrollAttendanceAudit.objects.filter(
                attendance__work_date="2026-04-02"
            ).order_by("id").last().previous_values["worked_hours"],
            "7.00",
        )
        saved_attendance = self.client.get(
            "/api/v1/staff/purchasing/finance/payroll/attendance/",
            {"date": "2026-04-02"},
        )
        self.assertEqual(saved_attendance.status_code, 200, saved_attendance.data)
        self.assertEqual(saved_attendance.data["records"][0]["worked_hours"], "6.00")

        pdf = self.client.get(
            f"/api/v1/staff/purchasing/finance/payroll/{approved.data['id']}/payslips/{employee.pk}.pdf"
        )
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")

    def test_casual_pay_is_based_on_attended_days_and_extra_hours(self):
        employee = FinanceEmployee.objects.create(
            name="Casual Cleaner",
            employee_number="PAY-CASUAL-001",
            pay_basis=FinanceEmployee.PayBasis.DAILY,
            daily_rate_ugx=Decimal("80000.00"),
            scheduled_weekdays=[0],
        )
        entries = [
            {"employee_id": employee.pk, "status": "present", "worked_hours": "10"},
            {"employee_id": employee.pk, "status": "present", "worked_hours": "4"},
            {"employee_id": employee.pk, "status": "present", "worked_hours": "8"},
            {"employee_id": employee.pk, "status": "present", "worked_hours": "8"},
            {"employee_id": employee.pk, "status": "absent", "worked_hours": "0"},
        ]
        for work_date, entry in zip(
            ("2026-04-01", "2026-04-06", "2026-04-13", "2026-04-20", "2026-04-27"),
            entries,
        ):
            response = self.client.post(
                "/api/v1/staff/purchasing/finance/payroll/attendance/",
                {"date": work_date, "entries": [entry]},
                format="json",
            )
            self.assertEqual(response.status_code, 200, response.data)

        preview = self.client.post(
            "/api/v1/staff/purchasing/finance/payroll/preview/",
            {
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "employee_ids": [employee.pk],
            },
            format="json",
        )
        self.assertEqual(preview.status_code, 200, preview.data)
        line = preview.data["lines"][0]
        self.assertEqual(line["basic_salary_ugx"], "280000.00")
        self.assertEqual(line["overtime_ugx"], "20000.00")
        self.assertEqual(line["missed_days"], 1)
        self.assertEqual(line["net_salary_ugx"], "300000.00")

    def test_non_manager_cannot_read_or_change_payroll_attendance(self):
        user = get_user_model().objects.create_user(
            username="payroll-storekeeper",
            password="payroll-password",
            is_staff=True,
        )
        user.groups.add(Group.objects.get(name="Storekeeper"))
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}"
        )
        for path in (
            "/api/v1/staff/purchasing/finance/employees/",
            "/api/v1/staff/purchasing/finance/payroll/",
            "/api/v1/staff/purchasing/finance/payroll/attendance/",
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, 403, response.data)
        attendance_write = client.post(
            "/api/v1/staff/purchasing/finance/payroll/attendance/",
            {},
            format="json",
        )
        self.assertEqual(attendance_write.status_code, 403, attendance_write.data)


class EmployeeSelfServiceApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(
            username="self-service-manager",
            password="manager-password",
            is_staff=True,
        )
        self.manager.groups.add(Group.objects.get(name="Purchasing Manager"))
        self.employee_user = user_model.objects.create_user(
            username="self-service-employee",
            password="employee-password",
            is_staff=True,
        )
        self.employee_user.groups.add(Group.objects.get(name="Employee"))
        self.other_user = user_model.objects.create_user(
            username="other-self-service-employee",
            password="other-password",
            is_staff=True,
        )
        self.other_user.groups.add(Group.objects.get(name="Employee"))
        self.employee = FinanceEmployee.objects.create(
            name="Self Service Employee",
            employee_number="ESS-001",
            user=self.employee_user,
            basic_salary_ugx=Decimal("600000.00"),
            pay_basis=FinanceEmployee.PayBasis.MONTHLY,
            scheduled_weekdays=[0, 1, 2, 3, 4, 5, 6],
        )
        self.other_employee = FinanceEmployee.objects.create(
            name="Other Employee",
            employee_number="ESS-002",
            user=self.other_user,
        )
        self.employee_client = APIClient()
        self.employee_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=self.employee_user).key}"
            )
        )
        self.other_client = APIClient()
        self.other_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=self.other_user).key}"
            )
        )
        self.manager_client = APIClient()
        self.manager_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=self.manager).key}"
            )
        )
        self.cash_account = CashFinanceAccount.objects.create(
            name="Self service bank",
            kind=CashFinanceAccount.AccountKind.BANK,
            finance_account=FinanceAccount.objects.get(code="1000"),
            opening_balance_ugx=Decimal("500000.00"),
            opening_balance_date=date(2026, 4, 1),
        )

    def create_approved_payroll(self, amount=Decimal("600000.00")):
        payroll = PayrollPeriod.objects.create(
            name="April 2026",
            start_date=date(2026, 4, 1),
            end_date=date(2026, 4, 30),
            created_by=self.manager,
        )
        expense = FinanceAccount.objects.get(code="5000")
        liability = FinanceAccount.objects.filter(
            account_type=FinanceAccount.AccountType.LIABILITY
        ).first()
        entry = create_journal_entry(
            source_type=JournalEntry.SourceType.PAYROLL,
            source_id=payroll.pk,
            entry_date=payroll.end_date,
            memo="Approved test payroll",
            actor=self.manager,
            entries=[
                (expense, amount, Decimal("0"), "Payroll expense"),
                (liability, Decimal("0"), amount, "Payroll payable"),
            ],
        )
        payroll.journal_entry = entry
        payroll.status = PayrollPeriod.Status.APPROVED
        payroll.approved_by = self.manager
        payroll.save(update_fields=("journal_entry", "status", "approved_by"))
        PayrollLine.objects.create(
            payroll=payroll,
            employee=self.employee,
            basic_salary_ugx=amount,
            net_salary_ugx=amount,
        )
        return payroll

    def test_self_service_is_employee_scoped_and_salary_requests_can_be_cancelled(self):
        payroll = self.create_approved_payroll()
        overview = self.employee_client.get(
            "/api/v1/staff/purchasing/employee-self-service/"
        )
        self.assertEqual(overview.status_code, 200, overview.data)
        self.assertEqual(overview.data["employee"]["id"], self.employee.pk)
        self.assertEqual(overview.data["outstanding_salary_ugx"], "600000.00")

        salary = self.employee_client.get(
            "/api/v1/staff/purchasing/employee-self-service/salary/"
        )
        self.assertEqual(salary.status_code, 200, salary.data)
        self.assertEqual(len(salary.data["payrolls"]), 1)
        self.assertEqual(salary.data["payrolls"][0]["payroll_id"], payroll.pk)

        too_large = self.employee_client.post(
            "/api/v1/staff/purchasing/employee-self-service/requests/",
            {
                "request_type": "salary_payment",
                "payroll_id": payroll.pk,
                "amount_requested_ugx": "600001",
                "reason": "Delayed salary",
            },
            format="json",
        )
        self.assertEqual(too_large.status_code, 400, too_large.data)

        submitted = self.employee_client.post(
            "/api/v1/staff/purchasing/employee-self-service/requests/",
            {
                "request_type": "salary_payment",
                "payroll_id": payroll.pk,
                "amount_requested_ugx": "100000",
                "reason": "Delayed salary",
            },
            format="json",
        )
        self.assertEqual(submitted.status_code, 201, submitted.data)
        request_id = submitted.data["id"]
        self.assertTrue(submitted.data["submitted_at"])
        self.assertEqual(
            self.other_client.get(
                f"/api/v1/staff/purchasing/employee-self-service/requests/{request_id}/"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.employee_client.get(
                "/api/v1/staff/purchasing/staff-management/requests/"
            ).status_code,
            403,
        )
        staff_queue = self.manager_client.get(
            "/api/v1/staff/purchasing/staff-management/requests/"
        )
        self.assertEqual(staff_queue.status_code, 200, staff_queue.data)
        self.assertEqual(staff_queue.data["count"], 1)
        focused_request = self.manager_client.get(
            "/api/v1/staff/purchasing/staff-management/requests/",
            {"id": request_id},
        )
        self.assertEqual(focused_request.status_code, 200, focused_request.data)
        self.assertEqual(
            [row["id"] for row in focused_request.data["results"]],
            [request_id],
        )
        manager_role, _ = Group.objects.get_or_create(name="Manager")
        self.employee_user.groups.add(manager_role)
        self_approval = self.employee_client.post(
            f"/api/v1/staff/purchasing/staff-management/requests/{request_id}/decision/",
            {"action": "approve", "comments": "Attempted self-approval."},
            format="json",
        )
        self.assertEqual(self_approval.status_code, 403, self_approval.data)
        duplicate = self.employee_client.post(
            "/api/v1/staff/purchasing/employee-self-service/requests/",
            {
                "request_type": "salary_payment",
                "payroll_id": payroll.pk,
                "amount_requested_ugx": "100000",
                "reason": "Still delayed",
            },
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400, duplicate.data)

        cancelled = self.employee_client.post(
            f"/api/v1/staff/purchasing/employee-self-service/requests/{request_id}/cancel/",
            format="json",
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        self.assertEqual(cancelled.data["status"], EmployeeSelfServiceRequest.Status.CANCELLED)
        attendance_write = self.employee_client.post(
            "/api/v1/staff/purchasing/employee-self-service/attendance/",
            {"status": "present"},
            format="json",
        )
        self.assertEqual(attendance_write.status_code, 405)

    def test_self_service_is_available_to_staff_without_a_role_but_not_superusers(self):
        unassigned_user = get_user_model().objects.create_user(
            username="self-service-unassigned",
            password="employee-password",
            is_staff=True,
        )
        FinanceEmployee.objects.create(
            name="Unassigned Self Service Employee",
            employee_number="ESS-003",
            user=unassigned_user,
        )
        unassigned_client = APIClient()
        unassigned_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=unassigned_user).key}"
            )
        )

        page_access = unassigned_client.get("/api/v1/staff/page-access/")
        self.assertIn("employee-self-service", page_access.data["pages"])
        overview = unassigned_client.get(
            "/api/v1/staff/purchasing/employee-self-service/"
        )
        self.assertEqual(overview.status_code, 200, overview.data)

        superuser = get_user_model().objects.create_superuser(
            username="self-service-superuser",
            password="superuser-password",
            email="self-service-superuser@example.com",
        )
        superuser_client = APIClient()
        superuser_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=superuser).key}"
            )
        )
        superuser_access = superuser_client.get("/api/v1/staff/page-access/")
        self.assertNotIn("employee-self-service", superuser_access.data["pages"])
        self.assertEqual(
            superuser_client.get(
                "/api/v1/staff/purchasing/employee-self-service/"
            ).status_code,
            403,
        )

    def test_superuser_linking_a_staff_login_enables_employee_self_service(self):
        linked_user = get_user_model().objects.create_user(
            username="self-service-newly-linked",
            password="employee-password",
            is_staff=True,
        )
        employee = FinanceEmployee.objects.create(
            name="Newly Linked Employee",
            employee_number="ESS-004",
        )
        administrator = get_user_model().objects.create_superuser(
            username="self-service-link-admin",
            password="superuser-password",
            email="self-service-link-admin@example.com",
        )
        admin_client = APIClient()
        admin_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=administrator).key}"
            )
        )

        link_response = admin_client.patch(
            f"/api/v1/staff/purchasing/staff-management/employees/{employee.pk}/",
            {"user_id": linked_user.pk},
            format="json",
        )
        self.assertEqual(link_response.status_code, 200, link_response.data)
        self.assertEqual(link_response.data["user_id"], linked_user.pk)

        linked_client = APIClient()
        linked_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=linked_user).key}"
        )
        overview = linked_client.get(
            "/api/v1/staff/purchasing/employee-self-service/"
        )
        self.assertEqual(overview.status_code, 200, overview.data)
        self.assertEqual(overview.data["employee"]["id"], employee.pk)

    def test_manager_can_open_a_specific_employee_leave_request(self):
        start = timezone.localdate() + timedelta(days=5)
        submitted = self.employee_client.post(
            "/api/v1/staff/purchasing/employee-self-service/leave-requests/",
            {
                "leave_type": "annual",
                "start_date": start.isoformat(),
                "end_date": (start + timedelta(days=2)).isoformat(),
                "reason": "Family commitment",
            },
            format="json",
        )
        self.assertEqual(submitted.status_code, 201, submitted.data)

        focused_request = self.manager_client.get(
            "/api/v1/staff/purchasing/staff-management/leave-requests/",
            {"id": submitted.data["id"]},
        )
        self.assertEqual(focused_request.status_code, 200, focused_request.data)
        self.assertEqual(
            [row["id"] for row in focused_request.data["results"]],
            [submitted.data["id"]],
        )

    def test_salary_disbursement_posts_journal_and_tracks_outstanding_balance(self):
        payroll = self.create_approved_payroll()
        submitted = self.employee_client.post(
            "/api/v1/staff/purchasing/employee-self-service/requests/",
            {
                "request_type": "salary_payment",
                "payroll_id": payroll.pk,
                "amount_requested_ugx": "80000",
                "reason": "Delayed salary",
            },
            format="json",
        )
        request_id = submitted.data["id"]
        decision = self.manager_client.post(
            f"/api/v1/staff/purchasing/staff-management/requests/{request_id}/decision/",
            {
                "action": "approve",
                "approved_amount_ugx": "80000",
                "comments": "Approved for payment.",
            },
            format="json",
        )
        self.assertEqual(decision.status_code, 200, decision.data)
        disbursement = self.manager_client.post(
            f"/api/v1/staff/purchasing/staff-management/requests/{request_id}/disburse/",
            {
                "amount_ugx": "80000",
                "cash_account_id": self.cash_account.pk,
                "payment_date": "2026-04-15",
                "idempotency_key": "ess-salary-payment-001",
            },
            format="json",
        )
        self.assertEqual(disbursement.status_code, 201, disbursement.data)
        request_row = EmployeeSelfServiceRequest.objects.get(pk=request_id)
        self.assertEqual(request_row.status, EmployeeSelfServiceRequest.Status.PAID)
        payment = EmployeeRequestDisbursement.objects.get(request=request_row)
        entry = payment.cash_transaction.journal_entry
        self.assertEqual(
            entry.lines.aggregate(total=Sum("debit_ugx"))["total"],
            Decimal("80000.00"),
        )
        self.assertEqual(
            entry.lines.aggregate(total=Sum("credit_ugx"))["total"],
            Decimal("80000.00"),
        )
        salary = self.employee_client.get(
            "/api/v1/staff/purchasing/employee-self-service/salary/"
        )
        self.assertEqual(Decimal(salary.data["payrolls"][0]["paid_ugx"]), Decimal("80000"))
        self.assertEqual(
            Decimal(salary.data["payrolls"][0]["outstanding_ugx"]),
            Decimal("520000"),
        )
        self.assertEqual(payroll.status, PayrollPeriod.Status.APPROVED)

    def test_advance_deduction_only_starts_after_disbursement(self):
        for day in range(1, 31):
            PayrollAttendance.objects.create(
                employee=self.employee,
                work_date=date(2026, 4, day),
                status=PayrollAttendance.Status.PRESENT,
                worked_hours=Decimal("8.00"),
                created_by=self.manager,
                updated_by=self.manager,
            )
        advance_account, _ = FinanceAccount.objects.get_or_create(
            code="1590",
            defaults={
                "name": "Employee Advances Receivable",
                "account_type": FinanceAccount.AccountType.ASSET,
            },
        )
        submitted = self.employee_client.post(
            "/api/v1/staff/purchasing/employee-self-service/requests/",
            {
                "request_type": "salary_advance",
                "amount_requested_ugx": "120000",
                "reason": "medical_expenses",
                "message": "Urgent medical expenses.",
            },
            format="json",
        )
        request_id = submitted.data["id"]
        decision = self.manager_client.post(
            f"/api/v1/staff/purchasing/staff-management/requests/{request_id}/decision/",
            {
                "action": "approve",
                "approved_amount_ugx": "120000",
                "repayment_per_period_ugx": "30000",
                "repayment_start_period": "2026-04-01",
                "advance_account_id": advance_account.pk,
                "comments": "Repay over four periods.",
            },
            format="json",
        )
        self.assertEqual(decision.status_code, 200, decision.data)

        preview_url = "/api/v1/staff/purchasing/finance/payroll/preview/"
        preview_data = {
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "employee_ids": [self.employee.pk],
        }
        before_disbursement = self.manager_client.post(
            preview_url, preview_data, format="json"
        )
        self.assertEqual(before_disbursement.status_code, 200, before_disbursement.data)
        self.assertEqual(
            before_disbursement.data["lines"][0]["advance_repayment_ugx"],
            "0.00",
        )

        paid = self.manager_client.post(
            f"/api/v1/staff/purchasing/staff-management/requests/{request_id}/disburse/",
            {
                "amount_ugx": "120000",
                "cash_account_id": self.cash_account.pk,
                "payment_date": "2026-04-15",
                "idempotency_key": "ess-advance-payment-001",
            },
            format="json",
        )
        self.assertEqual(paid.status_code, 201, paid.data)
        preview = self.manager_client.post(
            preview_url, preview_data, format="json"
        )
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(
            preview.data["lines"][0]["advance_repayment_ugx"],
            "30000.00",
        )
        payroll = self.manager_client.post(
            "/api/v1/staff/purchasing/finance/payroll/",
            {
                "name": "April payroll with advance",
                **preview_data,
                "employee_ids": [self.employee.pk],
                "salary_expense_account_id": FinanceAccount.objects.get(code="5000").pk,
                "salary_liability_account_id": FinanceAccount.objects.filter(
                    account_type=FinanceAccount.AccountType.LIABILITY
                ).first().pk,
                "preview_hash": preview.data["preview_hash"],
            },
            format="json",
        )
        self.assertEqual(payroll.status_code, 201, payroll.data)
        line = PayrollLine.objects.get(employee=self.employee)
        self.assertEqual(line.advance_repayment_ugx, Decimal("30000.00"))
        self.assertEqual(line.net_salary_ugx, Decimal("570000.00"))
        repayment = EmployeeAdvanceRepayment.objects.get(payroll_line=line)
        self.assertEqual(repayment.amount_ugx, Decimal("30000.00"))


class StaffExpenseRequestsApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.worker = user_model.objects.create_user(
            username="expense-worker",
            password="expense-worker-password",
            is_staff=True,
        )
        self.worker.groups.add(Group.objects.get(name="Employee"))
        self.manager = user_model.objects.create_user(
            username="expense-manager",
            password="expense-manager-password",
            is_staff=True,
        )
        self.manager.groups.add(Group.objects.get(name="Purchasing Manager"))
        self.category = FinanceExpenseCategory.objects.create(
            name="Staff travel",
            code="STAFF-TRAVEL",
            account=FinanceAccount.objects.get(code="5000"),
        )
        self.worker_client = APIClient()
        self.worker_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.worker).key}"
        )
        self.manager_client = APIClient()
        self.manager_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.manager).key}"
        )
        self.url = "/api/v1/staff/purchasing/expenses/"
        self.request_data = {
            "category_id": self.category.pk,
            "expense_date": date.today().isoformat(),
            "description": "Taxi to supplier meeting",
            "amount_ugx": "25000.00",
        }

    def test_staff_can_submit_and_only_reviewer_can_see_the_review_queue(self):
        submitted = self.worker_client.post(
            self.url,
            self.request_data,
            format="json",
        )

        self.assertEqual(submitted.status_code, 201, submitted.data)
        self.assertEqual(submitted.data["status"], "pending")
        self.assertTrue(submitted.data["is_mine"])

        worker_workspace = self.worker_client.get(self.url)
        self.assertEqual(worker_workspace.status_code, 200, worker_workspace.data)
        self.assertFalse(worker_workspace.data["can_review"])
        self.assertEqual(len(worker_workspace.data["requests"]), 1)

        other_worker = get_user_model().objects.create_user(
            username="another-expense-worker",
            password="another-expense-worker-password",
            is_staff=True,
        )
        other_worker.groups.add(Group.objects.get(name="Employee"))
        other_worker_client = APIClient()
        other_worker_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=other_worker).key}"
            )
        )
        other_worker_workspace = other_worker_client.get(self.url)
        self.assertEqual(
            other_worker_workspace.status_code,
            200,
            other_worker_workspace.data,
        )
        self.assertFalse(other_worker_workspace.data["can_review"])
        self.assertEqual(other_worker_workspace.data["requests"], [])

        manager_workspace = self.manager_client.get(self.url)
        self.assertEqual(manager_workspace.status_code, 200, manager_workspace.data)
        self.assertTrue(manager_workspace.data["can_review"])
        self.assertEqual(len(manager_workspace.data["requests"]), 1)
        self.assertFalse(manager_workspace.data["requests"][0]["is_mine"])

    def test_default_categories_are_available_and_selected_category_is_tracked(self):
        workspace = self.worker_client.get(self.url)
        self.assertEqual(workspace.status_code, 200, workspace.data)
        categories = {
            category["name"]: category["id"]
            for category in workspace.data["categories"]
        }
        expected_categories = {
            "Bar",
            "Kitchen",
            "Maintenance",
            "Staff",
            "Animal",
            "Utilities",
        }
        self.assertTrue(expected_categories.issubset(categories))
        self.assertEqual(
            FinanceExpenseCategory.objects.get(pk=categories["Bar"]).account_id,
            FinanceAccount.objects.get(code="5000").pk,
        )

        payload = {
            **self.request_data,
            "category_id": categories["Bar"],
        }
        submitted = self.worker_client.post(self.url, payload, format="json")

        self.assertEqual(submitted.status_code, 201, submitted.data)
        self.assertEqual(submitted.data["category_id"], categories["Bar"])
        self.assertEqual(submitted.data["category"], "Bar")

        refreshed_workspace = self.worker_client.get(self.url)
        self.assertEqual(refreshed_workspace.status_code, 200, refreshed_workspace.data)
        self.assertEqual(refreshed_workspace.data["requests"][0]["category"], "Bar")

    def test_manager_approval_posts_expense_and_balanced_journal(self):
        submitted = self.worker_client.post(
            self.url,
            self.request_data,
            format="json",
        )
        self.assertEqual(submitted.status_code, 201, submitted.data)

        decision = self.manager_client.post(
            f"{self.url}{submitted.data['id']}/decision/",
            {"decision": "approved", "notes": "Receipt checked"},
            format="json",
        )

        self.assertEqual(decision.status_code, 200, decision.data)
        self.assertEqual(decision.data["status"], "approved")
        self.assertTrue(decision.data["journal_reference"])
        self.assertEqual(
            ManualFinanceTransaction.objects.filter(
                reference=decision.data["finance_reference"],
                status=ManualFinanceTransaction.Status.POSTED,
            ).count(),
            1,
        )
        entry = JournalEntry.objects.get(reference=decision.data["journal_reference"])
        totals = entry.lines.aggregate(
            debit=Sum("debit_ugx"),
            credit=Sum("credit_ugx"),
        )
        self.assertEqual(totals["debit"], Decimal("25000.00"))
        self.assertEqual(totals["credit"], Decimal("25000.00"))
        finance_register = self.manager_client.get(
            "/api/v1/staff/purchasing/finance/transactions/"
        )
        self.assertEqual(finance_register.status_code, 403, finance_register.data)
        admin = get_user_model().objects.create_superuser(
            username="expense-register-admin",
            email="expense-register-admin@example.com",
            password="expense-register-admin-password",
        )
        admin_client = APIClient()
        admin_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=admin).key}"
        )
        finance_register = admin_client.get(
            "/api/v1/staff/purchasing/finance/transactions/"
        )
        self.assertEqual(finance_register.status_code, 200, finance_register.data)
        self.assertIn(
            decision.data["finance_reference"],
            [row["reference"] for row in finance_register.data],
        )

    def test_submitter_cannot_approve_own_expense(self):
        submitted = self.manager_client.post(
            self.url,
            self.request_data,
            format="json",
        )
        self.assertEqual(submitted.status_code, 201, submitted.data)

        decision = self.manager_client.post(
            f"{self.url}{submitted.data['id']}/decision/",
            {"decision": "approved"},
            format="json",
        )

        self.assertEqual(decision.status_code, 403, decision.data)
        self.assertEqual(
            StaffExpenseRequest.objects.get(pk=submitted.data["id"]).status,
            StaffExpenseRequest.Status.PENDING,
        )

    def test_staff_without_approver_role_cannot_review_expenses(self):
        submitted = self.worker_client.post(
            self.url,
            self.request_data,
            format="json",
        )
        self.assertEqual(submitted.status_code, 201, submitted.data)

        hr_user = get_user_model().objects.create_user(
            username="expense-hr-user",
            password="expense-hr-password",
            is_staff=True,
        )
        hr_user.groups.add(Group.objects.get(name="HR Manager"))
        hr_client = APIClient()
        hr_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=hr_user).key}"
        )
        decision = hr_client.post(
            f"{self.url}{submitted.data['id']}/decision/",
            {"decision": "approved"},
            format="json",
        )

        self.assertEqual(decision.status_code, 403, decision.data)

    def test_rejection_does_not_create_finance_transaction(self):
        submitted = self.worker_client.post(
            self.url,
            self.request_data,
            format="json",
        )
        self.assertEqual(submitted.status_code, 201, submitted.data)

        decision = self.manager_client.post(
            f"{self.url}{submitted.data['id']}/decision/",
            {"decision": "rejected", "notes": "Please provide a clearer receipt."},
            format="json",
        )

        self.assertEqual(decision.status_code, 200, decision.data)
        self.assertEqual(decision.data["status"], "rejected")
        self.assertFalse(decision.data["journal_reference"])
        self.assertFalse(decision.data["finance_reference"])
        self.assertFalse(
            ManualFinanceTransaction.objects.filter(
                idempotency_key=f"staff-expense:{submitted.data['id']}"
            ).exists()
        )

    def test_admin_can_review_another_staff_expense(self):
        submitted = self.worker_client.post(
            self.url,
            self.request_data,
            format="json",
        )
        self.assertEqual(submitted.status_code, 201, submitted.data)

        admin = get_user_model().objects.create_superuser(
            username="expense-admin",
            email="expense-admin@example.com",
            password="expense-admin-password",
        )
        admin_client = APIClient()
        admin_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=admin).key}"
        )
        decision = admin_client.post(
            f"{self.url}{submitted.data['id']}/decision/",
            {"decision": "approved"},
            format="json",
        )

        self.assertEqual(decision.status_code, 200, decision.data)
        self.assertEqual(decision.data["status"], "approved")


class StaffManagementFoundationApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="hr-manager",
            password="hr-password",
            is_staff=True,
        )
        self.user.groups.add(Group.objects.get(name="HR Manager"))
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}"
        )
        self.payroll_manager = user_model.objects.create_user(
            username="payroll-manager",
            password="payroll-manager-password",
            is_staff=True,
        )
        self.payroll_manager.groups.add(Group.objects.get(name="Purchasing Manager"))
        self.payroll_client = APIClient()
        self.payroll_client.credentials(
            HTTP_AUTHORIZATION=(
                f"Token {Token.objects.create(user=self.payroll_manager).key}"
            )
        )

    def test_staff_records_are_shared_with_payroll(self):
        department_response = self.client.post(
            "/api/v1/staff/purchasing/staff-management/departments/",
            {"name": "Kitchen", "code": "KITCHEN"},
            format="json",
        )
        self.assertEqual(department_response.status_code, 201, department_response.data)

        position_response = self.client.post(
            "/api/v1/staff/purchasing/staff-management/positions/",
            {
                "name": "Chef",
                "department_id": department_response.data["id"],
                "responsibilities": "Lead kitchen service.",
            },
            format="json",
        )
        self.assertEqual(position_response.status_code, 201, position_response.data)

        employee_response = self.client.post(
            "/api/v1/staff/purchasing/staff-management/employees/",
            {
                "first_name": "Amina",
                "last_name": "Namara",
                "employee_number": "KAL-EMP-001",
                "department_id": department_response.data["id"],
                "position_id": position_response.data["id"],
                "employment_type": "permanent",
                "basic_salary_ugx": "950000.00",
                "scheduled_weekdays": [0, 1, 2, 3, 4],
                "national_id": "NIN-PRIVATE-001",
                "bank_account_number": "123456789",
            },
            format="json",
        )
        self.assertEqual(employee_response.status_code, 201, employee_response.data)
        employee = FinanceEmployee.objects.get(employee_number="KAL-EMP-001")
        self.assertEqual(employee.name, "Amina Namara")
        self.assertEqual(employee.position_id, position_response.data["id"])
        self.assertEqual(employee.basic_salary_ugx, Decimal("950000.00"))

        denied_payroll_employees = self.client.get(
            "/api/v1/staff/purchasing/finance/employees/"
        )
        self.assertEqual(denied_payroll_employees.status_code, 403)
        payroll_employees = self.payroll_client.get(
            "/api/v1/staff/purchasing/finance/employees/"
        )
        self.assertEqual(payroll_employees.status_code, 200, payroll_employees.data)
        self.assertEqual(
            [row["id"] for row in payroll_employees.data],
            [employee.pk],
        )
        staff_rows = self.client.get(
            "/api/v1/staff/purchasing/staff-management/employees/"
        )
        self.assertEqual(staff_rows.status_code, 200, staff_rows.data)
        self.assertNotIn("national_id", staff_rows.data[0])
        self.assertNotIn("bank_account_number", staff_rows.data[0])
        employee_detail = self.client.get(
            f"/api/v1/staff/purchasing/staff-management/employees/{employee.pk}/"
        )
        self.assertEqual(employee_detail.status_code, 200, employee_detail.data)
        self.assertEqual(employee_detail.data["national_id"], "NIN-PRIVATE-001")
        self.assertEqual(employee_detail.data["bank_account_number"], "123456789")
        updated_response = self.client.patch(
            f"/api/v1/staff/purchasing/staff-management/employees/{employee.pk}/",
            {"basic_salary_ugx": "1000000.00"},
            format="json",
        )
        self.assertEqual(updated_response.status_code, 200, updated_response.data)
        payroll_employees = self.payroll_client.get(
            "/api/v1/staff/purchasing/finance/employees/"
        )
        self.assertEqual(payroll_employees.data[0]["basic_salary_ugx"], "1000000.00")
        legacy_create = self.payroll_client.post(
            "/api/v1/staff/purchasing/finance/employees/",
            {"name": "Duplicate route", "employee_number": "KAL-EMP-003"},
            format="json",
        )
        self.assertEqual(legacy_create.status_code, 405)
        self.assertEqual(StaffManagementAuditLog.objects.count(), 4)

    def test_employee_profile_photo_upload_is_returned_in_register(self):
        image = SimpleUploadedFile(
            "employee.png",
            b"employee-image-data",
            content_type="image/png",
        )
        photo_url = "https://res.cloudinary.com/test/image/upload/employee.png"
        with patch(
            "purchasing.staff_management._upload_cloudinary_image",
            return_value={
                "secure_url": photo_url,
                "public_id": "kalitusi/employee_profiles/test-image",
            },
        ) as upload_image:
            response = self.client.post(
                "/api/v1/staff/purchasing/staff-management/employees/",
                {
                    "first_name": "Photo",
                    "last_name": "Employee",
                    "employee_number": "KAL-EMP-PHOTO-001",
                    "scheduled_weekdays": "[0,1,2,3,4]",
                    "is_active": "true",
                    "image_file": image,
                },
                format="multipart",
            )

        self.assertEqual(response.status_code, 201, response.data)
        upload_image.assert_called_once()
        employee = FinanceEmployee.objects.get(
            employee_number="KAL-EMP-PHOTO-001"
        )
        self.assertEqual(employee.profile_photo_url, photo_url)
        self.assertEqual(response.data["profile_photo_url"], photo_url)

        listed = self.client.get(
            "/api/v1/staff/purchasing/staff-management/employees/"
        )
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data[0]["profile_photo_url"], photo_url)

    def test_only_superusers_can_delete_employee_records_and_linked_history(self):
        employee = FinanceEmployee.objects.create(
            name="Delete Candidate",
            employee_number="KAL-EMP-DELETE-001",
        )
        denied = self.client.delete(
            f"/api/v1/staff/purchasing/staff-management/employees/{employee.pk}/"
        )
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(FinanceEmployee.objects.filter(pk=employee.pk).exists())

        owner = get_user_model().objects.create_superuser(
            username="staff-delete-owner",
            password="owner-password",
        )
        owner_client = APIClient()
        owner_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=owner).key}"
        )
        deleted = owner_client.delete(
            f"/api/v1/staff/purchasing/staff-management/employees/{employee.pk}/"
        )
        self.assertEqual(deleted.status_code, 204, deleted.data)
        self.assertFalse(FinanceEmployee.objects.filter(pk=employee.pk).exists())
        audit = StaffManagementAuditLog.objects.get(
            actor=owner,
            action="deleted",
            object_type="employee",
            object_id=str(employee.pk),
        )
        self.assertEqual(audit.details["employee_number"], "KAL-EMP-DELETE-001")

        linked_user = get_user_model().objects.create_user(
            username="linked-delete-employee",
            password="linked-password",
            is_staff=True,
        )
        protected_employee = FinanceEmployee.objects.create(
            name="Protected Employee",
            employee_number="KAL-EMP-DELETE-002",
            user=linked_user,
        )
        StaffEmployeeAssignmentHistory.objects.create(
            employee=protected_employee,
            actor=owner,
            reason="Initial assignment",
        )
        attendance = PayrollAttendance.objects.create(
            employee=protected_employee,
            work_date=date(2090, 1, 2),
            status=PayrollAttendance.Status.PRESENT,
            created_by=owner,
            updated_by=owner,
        )
        attendance_audit = PayrollAttendanceAudit.objects.create(
            attendance=attendance,
            actor=owner,
            new_values={"status": PayrollAttendance.Status.PRESENT},
        )
        payroll = PayrollPeriod.objects.create(
            name="Employee deletion payroll",
            start_date=date(2090, 1, 1),
            end_date=date(2090, 1, 31),
            created_by=owner,
        )
        payroll_line = PayrollLine.objects.create(
            payroll=payroll,
            employee=protected_employee,
            basic_salary_ugx=Decimal("100000.00"),
            net_salary_ugx=Decimal("100000.00"),
        )
        colleague = FinanceEmployee.objects.create(
            name="Colleague Employee",
            employee_number="KAL-EMP-DELETE-003",
        )
        colleague_payroll_line = PayrollLine.objects.create(
            payroll=payroll,
            employee=colleague,
            basic_salary_ugx=Decimal("200000.00"),
            net_salary_ugx=Decimal("200000.00"),
        )
        journal_entry = JournalEntry.objects.create(
            source_type=JournalEntry.SourceType.PAYROLL,
            source_id=payroll.pk,
            memo="Employee deletion payroll",
            created_by=owner,
        )
        payroll.journal_entry = journal_entry
        payroll.save(update_fields=("journal_entry",))
        account = FinanceAccount.objects.create(
            code="DEL-EMP-EXP",
            name="Employee deletion expense",
            account_type="expense",
        )
        journal_line = JournalLine.objects.create(
            entry=journal_entry,
            account=account,
            debit_ugx=Decimal("100000.00"),
        )
        task = StaffTask.objects.create(
            title="Employee deletion task",
            employee=protected_employee,
            due_date=date(2090, 1, 2),
            allotted_hours=Decimal("1.00"),
            payroll_line=payroll_line,
            created_by=owner,
        )
        request = EmployeeSelfServiceRequest.objects.create(
            employee=protected_employee,
            request_type=EmployeeSelfServiceRequest.RequestType.SALARY_ADVANCE,
            amount_requested_ugx=Decimal("10000.00"),
            reason="Emergency",
        )
        request_history = EmployeeSelfServiceRequestHistory.objects.create(
            request=request,
            actor=owner,
            action="submitted",
        )

        deleted_with_history = owner_client.delete(
            f"/api/v1/staff/purchasing/staff-management/employees/{protected_employee.pk}/"
        )
        self.assertEqual(
            deleted_with_history.status_code, 204, deleted_with_history.data
        )
        self.assertFalse(
            FinanceEmployee.objects.filter(pk=protected_employee.pk).exists()
        )
        self.assertTrue(get_user_model().objects.filter(pk=linked_user.pk).exists())
        for model, record_id in (
            (StaffEmployeeAssignmentHistory, None),
            (PayrollAttendance, attendance.pk),
            (PayrollAttendanceAudit, attendance_audit.pk),
            (PayrollLine, payroll_line.pk),
            (StaffTask, task.pk),
            (EmployeeSelfServiceRequest, request.pk),
            (EmployeeSelfServiceRequestHistory, request_history.pk),
        ):
            if record_id is None:
                self.assertFalse(
                    model.objects.filter(employee=protected_employee).exists()
                )
            else:
                self.assertFalse(
                    model.objects.filter(pk=record_id).exists(), model.__name__
                )
        self.assertTrue(PayrollPeriod.objects.filter(pk=payroll.pk).exists())
        self.assertTrue(
            PayrollLine.objects.filter(pk=colleague_payroll_line.pk).exists()
        )
        self.assertTrue(JournalEntry.objects.filter(pk=journal_entry.pk).exists())
        self.assertTrue(JournalLine.objects.filter(pk=journal_line.pk).exists())
        self.assertTrue(FinanceAccount.objects.filter(pk=account.pk).exists())

        solo_employee = FinanceEmployee.objects.create(
            name="Solo Payroll Employee",
            employee_number="KAL-EMP-DELETE-004",
        )
        solo_payroll = PayrollPeriod.objects.create(
            name="Solo employee payroll",
            start_date=date(2091, 1, 1),
            end_date=date(2091, 1, 31),
            created_by=owner,
        )
        PayrollLine.objects.create(
            payroll=solo_payroll,
            employee=solo_employee,
            basic_salary_ugx=Decimal("100000.00"),
            net_salary_ugx=Decimal("100000.00"),
        )
        solo_journal = JournalEntry.objects.create(
            source_type=JournalEntry.SourceType.PAYROLL,
            source_id=solo_payroll.pk,
            memo="Solo employee payroll",
            created_by=owner,
        )
        solo_payroll.journal_entry = solo_journal
        solo_payroll.save(update_fields=("journal_entry",))
        deleted_solo = owner_client.delete(
            f"/api/v1/staff/purchasing/staff-management/employees/{solo_employee.pk}/"
        )
        self.assertEqual(deleted_solo.status_code, 204, deleted_solo.data)
        self.assertFalse(PayrollPeriod.objects.filter(pk=solo_payroll.pk).exists())
        self.assertFalse(JournalEntry.objects.filter(pk=solo_journal.pk).exists())

        self.assertTrue(
            StaffManagementAuditLog.objects.filter(
                actor=owner,
                action="deleted",
                object_id=str(protected_employee.pk),
            ).exists()
        )

    def test_non_hr_purchasing_role_cannot_read_staff_records(self):
        user = get_user_model().objects.create_user(
            username="purchasing-only",
            password="purchasing-password",
            is_staff=True,
        )
        user.groups.add(Group.objects.get(name="Purchasing Manager"))
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}"
        )

        response = client.get(
            "/api/v1/staff/purchasing/staff-management/employees/"
        )

        self.assertEqual(response.status_code, 403)

    def test_attendance_page_access_does_not_expose_employee_pay(self):
        role = Group.objects.create(name="Attendance-only test")
        StaffRolePageGrant.objects.create(group=role, page_id="attendance")
        user = get_user_model().objects.create_user(
            username="attendance-only",
            password="attendance-password",
            is_staff=True,
        )
        user.groups.add(role)
        FinanceEmployee.objects.create(
            name="Attendance Employee",
            employee_number="ATT-001",
            basic_salary_ugx=Decimal("950000.00"),
        )
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}"
        )

        response = client.get("/api/v1/staff/purchasing/finance/employees/")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn("basic_salary_ugx", response.data[0])
        self.assertNotIn("daily_rate_ugx", response.data[0])

    def test_position_must_match_employee_department(self):
        kitchen = FinanceDepartment.objects.create(name="Kitchen", code="KITCHEN")
        reception = FinanceDepartment.objects.create(name="Reception", code="RECEPTION")
        position = FinanceJobPosition.objects.create(
            name="Chef",
            department=kitchen,
        )

        response = self.client.post(
            "/api/v1/staff/purchasing/staff-management/employees/",
            {
                "name": "Test Employee",
                "employee_number": "KAL-EMP-002",
                "department_id": reception.pk,
                "position_id": position.pk,
                "basic_salary_ugx": "0",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(FinanceEmployee.objects.filter(employee_number="KAL-EMP-002").exists())

    def test_login_accounts_can_only_be_linked_by_superusers_and_cannot_be_reused(self):
        employees_url = "/api/v1/staff/purchasing/staff-management/employees/"
        account = get_user_model().objects.create_user(
            username="staff-login",
            password="staff-password",
            is_staff=True,
        )
        employee_data = {
            "first_name": "Amina",
            "last_name": "Namara",
            "employee_number": "KAL-EMP-LINK-001",
        }

        forbidden = self.client.post(
            employees_url,
            {**employee_data, "user_id": account.pk},
            format="json",
        )
        self.assertEqual(forbidden.status_code, 403)

        admin = get_user_model().objects.create_superuser(
            username="staff-link-admin",
            email="admin@example.com",
            password="admin-password",
        )
        admin_client = APIClient()
        admin_client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=admin).key}"
        )
        created = admin_client.post(
            employees_url,
            {**employee_data, "user_id": account.pk},
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["user_id"], account.pk)
        self.assertEqual(created.data["linked_account"], "staff-login")

        unlink_forbidden = self.client.patch(
            f"{employees_url}{created.data['id']}/",
            {"user_id": None},
            format="json",
        )
        self.assertEqual(unlink_forbidden.status_code, 403)

        duplicate = admin_client.post(
            employees_url,
            {
                **employee_data,
                "employee_number": "KAL-EMP-LINK-002",
                "user_id": account.pk,
            },
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400)

        admin_options = admin_client.get(
            "/api/v1/staff/purchasing/staff-management/account-link-options/"
        )
        self.assertTrue(admin_options.data["can_link_accounts"])
        linked_account = next(
            row for row in admin_options.data["accounts"] if row["id"] == account.pk
        )
        self.assertEqual(
            linked_account["linked_employee"]["employee_id"],
            created.data["id"],
        )
        manager_options = self.client.get(
            "/api/v1/staff/purchasing/staff-management/account-link-options/"
        )
        self.assertEqual(
            manager_options.data,
            {"can_link_accounts": False, "accounts": []},
        )


class StaffOrganizationManagementApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="organization-hr",
            password="organization-hr-password",
            is_staff=True,
        )
        self.user.groups.add(Group.objects.get(name="HR Manager"))
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}"
        )
        self.departments_url = "/api/v1/staff/purchasing/staff-management/departments/"
        self.positions_url = "/api/v1/staff/purchasing/staff-management/positions/"
        self.employees_url = "/api/v1/staff/purchasing/staff-management/employees/"

    def create_department(self, name):
        response = self.client.post(
            self.departments_url,
            {"name": name},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def create_position(self, department_id, name):
        response = self.client.post(
            self.positions_url,
            {"department_id": department_id, "name": name},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def create_employee(self, employee_number, department_id=None, position_id=None):
        return self.client.post(
            self.employees_url,
            {
                "first_name": "Test",
                "last_name": employee_number,
                "employee_number": employee_number,
                "department_id": department_id,
                "position_id": position_id,
                "basic_salary_ugx": "0",
            },
            format="json",
        )

    def test_suggested_departments_are_idempotent_and_codes_are_generated(self):
        first = self.client.put(self.departments_url, {}, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data["created_count"], 12)

        second = self.client.put(self.departments_url, {}, format="json")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["created_count"], 0)
        self.assertEqual(FinanceDepartment.objects.count(), 12)

        kitchen = FinanceDepartment.objects.get(name="Kitchen")
        self.assertEqual(kitchen.code, "KITCHEN")
        duplicate = self.client.post(
            self.departments_url,
            {"name": "kitchen", "code": "OTHER"},
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400)

    def test_assignments_counts_history_filters_and_safe_deactivation(self):
        kitchen = self.create_department("Kitchen")
        farm = self.create_department("Farm & Livestock")
        cook = self.create_position(kitchen["id"], "Cook")
        farm_manager = self.create_position(farm["id"], "Farm Manager")
        kitchen_cook = self.create_position(kitchen["id"], "Head Chef")
        reports_to = self.client.patch(
            f"{self.positions_url}{cook['id']}/",
            {"reports_to_id": kitchen_cook["id"]},
            format="json",
        )
        self.assertEqual(reports_to.status_code, 200, reports_to.data)
        reporting_cycle = self.client.patch(
            f"{self.positions_url}{kitchen_cook['id']}/",
            {"reports_to_id": cook["id"]},
            format="json",
        )
        self.assertEqual(reporting_cycle.status_code, 400)
        duplicate = self.client.post(
            self.positions_url,
            {"name": "Cook", "department_id": kitchen["id"]},
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400)

        employee_response = self.create_employee("ORG-EMP-001", kitchen["id"], cook["id"])
        self.assertEqual(employee_response.status_code, 201, employee_response.data)
        employee_id = employee_response.data["id"]
        department_update = self.client.patch(
            f"{self.departments_url}{kitchen['id']}/",
            {
                "manager_id": employee_id,
                "description": "Kitchen production and service.",
            },
            format="json",
        )
        self.assertEqual(department_update.status_code, 200, department_update.data)
        self.assertEqual(department_update.data["manager_id"], employee_id)
        self.assertEqual(department_update.data["description"], "Kitchen production and service.")
        kitchen_detail = self.client.get(f"{self.departments_url}{kitchen['id']}/")
        self.assertEqual(kitchen_detail.data["employee_count"], 1)
        self.assertEqual(kitchen_detail.data["active_employee_count"], 1)
        self.assertEqual(kitchen_detail.data["positions"][0]["employee_count"], 1)
        position_detail = self.client.get(f"{self.positions_url}{cook['id']}/")
        self.assertEqual(position_detail.status_code, 200, position_detail.data)
        self.assertEqual(position_detail.data["employees"][0]["id"], employee_id)
        overview = self.client.get(
            "/api/v1/staff/purchasing/staff-management/overview/"
        )
        self.assertEqual(overview.status_code, 200, overview.data)
        self.assertEqual(overview.data["total_departments"], 2)
        self.assertEqual(overview.data["employees_assigned"], 1)

        blocked_deactivation = self.client.patch(
            f"{self.departments_url}{kitchen['id']}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(blocked_deactivation.status_code, 400)
        self.assertEqual(int(blocked_deactivation.data["active_employee_count"]), 1)
        self.assertTrue(FinanceDepartment.objects.get(pk=kitchen["id"]).is_active)

        transfer = self.client.patch(
            f"{self.employees_url}{employee_id}/",
            {
                "department_id": farm["id"],
                "position_id": farm_manager["id"],
                "assignment_reason": "Transferred to farm operations",
            },
            format="json",
        )
        self.assertEqual(transfer.status_code, 200, transfer.data)
        self.assertEqual(FinanceDepartment.objects.get(pk=kitchen["id"]).employees.count(), 0)
        self.assertEqual(FinanceDepartment.objects.get(pk=farm["id"]).employees.count(), 1)
        self.assertEqual(FinanceJobPosition.objects.get(pk=cook["id"]).employees.count(), 0)
        self.assertEqual(FinanceJobPosition.objects.get(pk=farm_manager["id"]).employees.count(), 1)

        promotion = self.client.patch(
            f"{self.employees_url}{employee_id}/",
            {"position_id": kitchen_cook["id"], "department_id": kitchen["id"]},
            format="json",
        )
        self.assertEqual(promotion.status_code, 200, promotion.data)
        self.assertEqual(
            StaffEmployeeAssignmentHistory.objects.filter(employee_id=employee_id).count(),
            3,
        )
        employee_detail = self.client.get(f"{self.employees_url}{employee_id}/")
        self.assertEqual(len(employee_detail.data["assignment_history"]), 3)
        self.assertEqual(employee_detail.data["assignment_history"][1]["reason"], "Transferred to farm operations")

        search = self.client.get(self.departments_url, {"q": "KITCH", "status": "active"})
        self.assertEqual([row["id"] for row in search.data], [kitchen["id"]])
        position_search = self.client.get(self.positions_url, {"q": cook["code"]})
        self.assertEqual([row["id"] for row in position_search.data], [cook["id"]])

    def test_inactive_records_are_excluded_from_new_employee_assignments(self):
        department = self.create_department("Reception")
        position = self.create_position(department["id"], "Receptionist")
        employee = self.create_employee("ORG-EMP-002", department["id"], position["id"])
        self.assertEqual(employee.status_code, 201, employee.data)
        employee_id = employee.data["id"]
        inactive_employee = self.client.patch(
            f"{self.employees_url}{employee_id}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(inactive_employee.status_code, 200, inactive_employee.data)
        inactive_position = self.client.patch(
            f"{self.positions_url}{position['id']}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(inactive_position.status_code, 200, inactive_position.data)
        retained_employee_update = self.client.patch(
            f"{self.employees_url}{employee_id}/",
            {"basic_salary_ugx": "1000"},
            format="json",
        )
        self.assertEqual(retained_employee_update.status_code, 200, retained_employee_update.data)
        create_employee = self.create_employee("ORG-EMP-003", department["id"], position["id"])
        self.assertEqual(create_employee.status_code, 400, create_employee.data)

        active_positions = self.client.get(self.positions_url, {"status": "active"})
        self.assertEqual(active_positions.data, [])
        inactive_department = self.client.patch(
            f"{self.departments_url}{department['id']}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(inactive_department.status_code, 200, inactive_department.data)
        retained_department_update = self.client.patch(
            f"{self.employees_url}{employee_id}/",
            {"basic_salary_ugx": "2000"},
            format="json",
        )
        self.assertEqual(retained_department_update.status_code, 200, retained_department_update.data)
        employee_in_inactive_department = self.create_employee("ORG-EMP-004", department["id"])
        self.assertEqual(employee_in_inactive_department.status_code, 400)


class ExternalBusinessOrderApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="external-order-manager",
            password="external-order-password",
            is_staff=True,
        )
        self.user.groups.add(Group.objects.get(name="Purchasing Manager"))
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}"
        )
        self.location = InventoryLocation.objects.create(
            name="External Order Kitchen",
            code="EXTERNAL-KITCHEN",
            location_type="kitchen",
        )
        self.category = Category.objects.create(name="External Test Menu")
        self.eggs = self.make_item("Eggs", "piece", "300")
        self.chapatti = self.make_item("Chapatti", "piece", "1000")
        self.tomatoes = self.make_item("Tomatoes", "g", "4")
        self.onions = self.make_item("Onions", "g", "6")
        self.oil = self.make_item("Cooking Oil", "ml", "10")
        self.mushrooms = self.make_item("Mushrooms", "g", "8")
        self.bananas = self.make_item("Bananas", "piece", "1500")
        self.flour = self.make_item("Pancake Flour", "g", "5")
        for item, quantity in (
            (self.eggs, "100"),
            (self.chapatti, "100"),
            (self.tomatoes, "5000"),
            (self.onions, "5000"),
            (self.oil, "5000"),
            (self.mushrooms, "5000"),
            (self.bananas, "100"),
            (self.flour, "5000"),
        ):
            post_inventory_movement(
                item=item,
                location=self.location,
                movement_type=InventoryStockMovement.MovementType.OPENING,
                quantity_in=Decimal(quantity),
                unit_cost_ugx=item.average_unit_cost_ugx,
                actor=self.user,
                source_type="external-order-test",
                source_id=f"opening-{item.pk}",
            )
        self.egg_rolex = self.make_product("Egg Rolex", 5000)
        self.mushroom_rolex = self.make_product("Mushroom Rolex", 6000)
        self.banana_pancake = self.make_product("Banana Pancake", 7000)
        self.make_recipe(
            self.egg_rolex,
            (
                (self.eggs, "2", "piece"),
                (self.chapatti, "1", "piece"),
                (self.tomatoes, "100", "g"),
                (self.onions, "30", "g"),
                (self.oil, "10", "ml"),
            ),
        )
        self.make_recipe(
            self.mushroom_rolex,
            (
                (self.eggs, "1", "piece"),
                (self.chapatti, "1", "piece"),
                (self.mushrooms, "100", "g"),
                (self.oil, "10", "ml"),
            ),
        )
        self.make_recipe(
            self.banana_pancake,
            (
                (self.bananas, "1", "piece"),
                (self.flour, "150", "g"),
                (self.eggs, "1", "piece"),
            ),
        )

    def make_item(self, name, unit, cost):
        return PurchasingItem.objects.create(
            name=name,
            category="Ingredients",
            sku=f"EXT-{name.upper().replace(' ', '-')}",
            unit_of_measure=unit,
            average_unit_cost_ugx=Decimal(cost),
        )

    def make_product(self, name, price):
        return Product.objects.create(
            name=name,
            category=self.category,
            price_ugx=price,
            product_type=Product.ProductType.COMPOSITE,
            track_stock=True,
            recipe_enabled=True,
            stock_deduction_stage="completed",
        )

    def make_recipe(self, product, ingredients):
        recipe = Recipe.objects.create(
            product=product,
            name=f"{product.name} Recipe",
            code=f"EXT-{product.pk}",
            serving_size=1,
            other_cost_ugx=Decimal("200"),
            is_active=True,
            created_by=self.user,
        )
        for item, quantity, unit in ingredients:
            RecipeIngredient.objects.create(
                recipe=recipe,
                item=item,
                quantity=Decimal(quantity),
                unit_of_measure=unit,
            )
        return recipe

    def test_external_order_recipe_availability_preparation_invoice_payment_and_reports(self):
        created = self.client.post(
            "/api/v1/staff/purchasing/external-orders/",
            {
                "business_name": "Lakeview Cafe",
                "contact_person": "Jane Buyer",
                "phone": "+256700123456",
                "email": "buyer@example.com",
                "delivery_address": "Jinja Road",
                "delivery_notes": "Use side entrance",
                "order_date": date.today().isoformat(),
                "required_delivery_date": date.today().isoformat(),
                "payment_due_date": (date.today() + timedelta(days=7)).isoformat(),
                "inventory_location_id": self.location.pk,
                "discount_ugx": 0,
                "tax_rate_percent": "18",
                "delivery_charge_ugx": 5000,
                "items": [
                    {
                        "product_id": self.egg_rolex.pk,
                        "quantity": 20,
                        "unit_price_ugx": 5000,
                        "special_instructions": "Separate the onions",
                    },
                    {
                        "product_id": self.mushroom_rolex.pk,
                        "quantity": 10,
                        "unit_price_ugx": 6000,
                        "special_instructions": "",
                    },
                    {
                        "product_id": self.banana_pancake.pk,
                        "quantity": 15,
                        "unit_price_ugx": 7000,
                        "special_instructions": "Extra bananas",
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        order_id = created.data["id"]
        egg_line = next(
            row for row in created.data["ingredients"] if row["item"] == "Eggs"
        )
        self.assertEqual(Decimal(egg_line["required_quantity"]), Decimal("40"))

        confirmed = self.client.post(
            f"/api/v1/staff/purchasing/external-orders/{order_id}/confirm/",
            {},
            format="json",
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(confirmed.data["status"], "accepted")

        prepared = self.client.post(
            f"/api/v1/staff/purchasing/external-orders/{order_id}/prepare/",
            {},
            format="json",
        )
        self.assertEqual(prepared.status_code, 200, prepared.data)
        repeated = self.client.post(
            f"/api/v1/staff/purchasing/external-orders/{order_id}/prepare/",
            {},
            format="json",
        )
        self.assertEqual(repeated.status_code, 400, repeated.data)
        self.assertEqual(
            InventoryStockMovement.objects.filter(
                source_type="external_order",
                source_id=str(order_id),
            ).count(),
            12,
        )

        ready = self.client.post(
            f"/api/v1/staff/purchasing/external-orders/{order_id}/ready/",
            {},
            format="json",
        )
        self.assertEqual(ready.status_code, 200, ready.data)
        self.assertEqual(ready.data["status"], "ready")
        self.assertIsNotNone(ready.data["invoice"])

        dispatched = self.client.post(
            f"/api/v1/staff/purchasing/external-orders/{order_id}/deliveries/",
            {
                "delivery_person": "Mark Driver",
                "delivery_date": date.today().isoformat(),
                "received_by": "",
                "notes": "Main dispatch",
                "items": [
                    {
                        "order_item_id": next(
                            item["id"] for item in ready.data["items"]
                            if item["product_name"] == "Egg Rolex"
                        ),
                        "quantity": 20,
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(dispatched.status_code, 201, dispatched.data)
        delivery_id = dispatched.data["deliveries"][0]["id"]
        delivered = self.client.post(
            f"/api/v1/staff/purchasing/external-orders/{order_id}/deliveries/{delivery_id}/confirm/",
            {"received_by": "Jane Buyer"},
            format="json",
        )
        self.assertEqual(delivered.status_code, 200, delivered.data)

        with patch(
            "core.payment_api_views.send_payment_receipt_email",
            return_value=False,
        ), patch(
            "core.payment_api_views.send_order_review_invitation_email",
            return_value=False,
        ):
            payment = self.client.post(
                "/api/v1/staff/payments/",
                {
                    "order_id": order_id,
                    "amount_ugx": 50000,
                    "method": "cash",
                    "transaction_reference": "EXT-PAYMENT-TEST-001",
                },
                format="json",
            )
        self.assertEqual(payment.status_code, 201, payment.data)
        paid_order = self.client.get(
            f"/api/v1/staff/purchasing/external-orders/{order_id}/"
        )
        self.assertEqual(paid_order.status_code, 200, paid_order.data)
        self.assertEqual(paid_order.data["amount_paid_ugx"], 50000)
        self.assertEqual(
            paid_order.data["balance_ugx"],
            paid_order.data["total_ugx"] - 50000,
        )

        report = self.client.get(
            "/api/v1/staff/purchasing/external-orders/reports/",
            {"start": date.today().isoformat(), "end": date.today().isoformat()},
        )
        self.assertEqual(report.status_code, 200, report.data)
        self.assertIn("sales_by_item", report.data["breakdowns"])
        self.assertIn("ingredient_consumption", report.data["breakdowns"])

        invoice = self.client.get(
            f"/api/v1/staff/purchasing/external-orders/{order_id}/invoice.pdf"
        )
        self.assertEqual(invoice.status_code, 200)
        self.assertEqual(invoice["Content-Type"], "application/pdf")
        self.assertTrue(
            SalesDocument.objects.filter(external_order_id=order_id).exists()
        )
        self.assertTrue(Payment.objects.filter(order_id=order_id).exists())


class InventoryMovementLedgerApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="movement-ledger-manager",
            password="movement-ledger-password",
            is_staff=True,
        )
        self.user.groups.add(Group.objects.get(name="Purchasing Manager"))
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}"
        )
        self.item = PurchasingItem.objects.create(
            name="Ledger Flour",
            category="Dry goods",
            sku="LEDGER-FLOUR",
            unit_of_measure="kg",
        )
        self.source = InventoryLocation.objects.create(
            name="Ledger Store",
            code="LEDGER-STORE",
        )
        self.destination = InventoryLocation.objects.create(
            name="Ledger Kitchen",
            code="LEDGER-KITCHEN",
            location_type="kitchen",
        )

    def test_manual_movements_are_idempotent_and_filterable(self):
        body = {
            "operation": "in",
            "item": self.item.pk,
            "location": self.source.pk,
            "quantity": "8",
            "unit_cost": "1250",
            "reason": "Opening stock",
            "idempotency_key": "movement-key-one",
        }
        first = self.client.post(
            "/api/v1/staff/purchasing/inventory/movement/",
            body,
            format="json",
        )
        repeated = self.client.post(
            "/api/v1/staff/purchasing/inventory/movement/",
            body,
            format="json",
        )
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(first.data["reference"], repeated.data["reference"])
        mismatched_retry = self.client.post(
            "/api/v1/staff/purchasing/inventory/movement/",
            {**body, "quantity": "9"},
            format="json",
        )
        self.assertEqual(mismatched_retry.status_code, 400)
        self.assertEqual(
            InventoryStockMovement.objects.filter(item=self.item).count(),
            1,
        )
        self.assertEqual(self.item.__class__.objects.get(pk=self.item.pk).quantity_on_hand, Decimal("8"))

        post_inventory_movement(
            item=self.item,
            location=self.source,
            movement_type=InventoryStockMovement.MovementType.ISSUE,
            quantity_out=Decimal("2"),
            unit_cost_ugx=Decimal("1250"),
            reason="Kitchen issue",
            actor=self.user,
            source_type="test",
            source_id="ledger-filter-issue",
            department="Kitchen",
        )
        today = date.today().isoformat()
        response = self.client.get(
            "/api/v1/staff/purchasing/inventory/movements/",
            {
                "range": "custom",
                "start": today,
                "end": today,
                "product": self.item.pk,
                "sku": "LEDGER-FLOUR",
                "category": "Dry goods",
                "movement_type": "issue",
                "location": self.source.pk,
                "department": "kitchen",
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(
            Decimal(response.data["summary"]["stock_out"]),
            Decimal("2"),
        )
        self.assertEqual(response.data["summary"]["transactions"], 1)

        detail = self.client.get(
            f"/api/v1/staff/purchasing/inventory/movements/{response.data['results'][0]['reference']}/"
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["department"], "Kitchen")
        self.assertEqual(detail.data["previous_balance"], "8.000")
        self.assertEqual(detail.data["new_balance"], "6.000")
        export = self.client.get(
            "/api/v1/staff/purchasing/inventory/movements/",
            {
                "range": "custom",
                "start": today,
                "end": today,
                "product": self.item.pk,
                "export": "csv",
            },
        )
        self.assertEqual(export.status_code, 200)
        self.assertIn(response.data["results"][0]["reference"], export.content.decode())

    def test_transfer_posts_linked_movements_and_reconciles_locations(self):
        post_inventory_movement(
            item=self.item,
            location=self.source,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal("10"),
            unit_cost_ugx=Decimal("900"),
            actor=self.user,
            source_type="test",
            source_id="transfer-opening",
        )
        response = self.client.post(
            "/api/v1/staff/purchasing/inventory/transfers/",
            {
                "item": self.item.pk,
                "source_location": self.source.pk,
                "destination_location": self.destination.pk,
                "quantity": "4",
                "notes": "Kitchen replenishment",
                "idempotency_key": "ledger-transfer-one",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        repeated = self.client.post(
            "/api/v1/staff/purchasing/inventory/transfers/",
            {
                "item": self.item.pk,
                "source_location": self.source.pk,
                "destination_location": self.destination.pk,
                "quantity": "4",
                "notes": "Kitchen replenishment",
                "idempotency_key": "ledger-transfer-one",
            },
            format="json",
        )
        self.assertEqual(repeated.status_code, 200, repeated.data)
        transfer = InventoryStockTransfer.objects.get(reference=response.data["reference"])
        self.assertEqual(transfer.source_movement.source_id, transfer.reference)
        self.assertEqual(transfer.destination_movement.source_id, transfer.reference)
        self.assertEqual(
            InventoryStockBalance.objects.get(
                item=self.item, location=self.source
            ).quantity_on_hand,
            Decimal("6"),
        )
        self.assertEqual(
            InventoryStockBalance.objects.get(
                item=self.item, location=self.destination
            ).quantity_on_hand,
            Decimal("4"),
        )
        self.assertEqual(
            JournalEntry.objects.filter(source_type="inventory_movement").count(),
            0,
        )

    def test_stock_item_crud_and_stock_count_approval_create_adjustments(self):
        created = self.client.post(
            "/api/v1/staff/purchasing/inventory/stock/",
            {
                "name": "Kitchen Rice",
                "sku": "KITCHEN-RICE",
                "category": "Raw ingredients",
                "item_type": "stock",
                "unit": "kg",
                "minimum": "30",
                "maximum": "100",
                "reorder_quantity": "50",
                "tracking_method": "batch_expiry",
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        item = PurchasingItem.objects.get(pk=created.data["id"])
        detail = self.client.get(
            f"/api/v1/staff/purchasing/inventory/stock/{item.pk}/"
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["minimum"], "30.000")

        post_inventory_movement(
            item=item,
            location=self.source,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal("20"),
            unit_cost_ugx=Decimal("3000"),
            actor=self.user,
            source_type="test",
            source_id="stock-count-opening",
        )
        count = self.client.post(
            "/api/v1/staff/purchasing/inventory/stock-taking/",
            {
                "location": self.source.pk,
                "notes": "Monthly kitchen count",
                "lines": [
                    {
                        "item": item.pk,
                        "physical_quantity": "18",
                        "reason": "Two kg missing",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(count.status_code, 201, count.data)
        submitted = self.client.post(
            f"/api/v1/staff/purchasing/inventory/stock-taking/{count.data['id']}/submit/",
            {},
            format="json",
        )
        self.assertEqual(submitted.status_code, 200, submitted.data)
        approved = self.client.post(
            f"/api/v1/staff/purchasing/inventory/stock-taking/{count.data['id']}/approve/",
            {},
            format="json",
        )
        self.assertEqual(approved.status_code, 200, approved.data)
        balance = InventoryStockBalance.objects.get(item=item, location=self.source)
        self.assertEqual(balance.quantity_on_hand, Decimal("18"))
        self.assertTrue(
            InventoryStockMovement.objects.filter(
                item=item,
                movement_type=InventoryStockMovement.MovementType.NEGATIVE_ADJUSTMENT,
                quantity_out=Decimal("2"),
            ).exists()
        )

    def test_stock_item_image_upload_uses_cloudinary_and_saves_url(self):
        image = SimpleUploadedFile(
            "rice.webp",
            b"valid image bytes",
            content_type="image/webp",
        )
        with patch(
            "purchasing.views._upload_cloudinary_image",
            return_value={
                "secure_url": "https://res.cloudinary.com/test/inventory/rice.webp",
                "public_id": "kalitusi/inventory_items/rice",
            },
        ) as upload:
            response = self.client.post(
                "/api/v1/staff/purchasing/inventory/stock/",
                {
                    "name": "Image Upload Rice",
                    "item_type": "stock",
                    "unit": "kg",
                    "image_file": image,
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 201, response.data)
        item = PurchasingItem.objects.get(pk=response.data["id"])
        self.assertEqual(
            item.image_url,
            "https://res.cloudinary.com/test/inventory/rice.webp",
        )
        self.assertEqual(item.image_public_id, "kalitusi/inventory_items/rice")
        upload.assert_called_once()

    def test_loss_and_approved_customer_return_create_accounting_and_ledger_records(self):
        post_inventory_movement(
            item=self.item,
            location=self.source,
            movement_type=InventoryStockMovement.MovementType.OPENING,
            quantity_in=Decimal("10"),
            unit_cost_ugx=Decimal("500"),
            actor=self.user,
            source_type="test",
            source_id="loss-opening",
        )
        loss = self.client.post(
            "/api/v1/staff/purchasing/inventory/loss/",
            {
                "item": self.item.pk,
                "location": self.source.pk,
                "quantity": "2",
                "reason": "damaged",
                "notes": "Broken packaging",
                "support_document_url": "https://example.test/loss-proof",
                "idempotency_key": "loss-key-one",
            },
            format="json",
        )
        self.assertEqual(loss.status_code, 201, loss.data)
        movement = InventoryStockMovement.objects.get(reference=loss.data["movement"])
        detail = self.client.get(
            f"/api/v1/staff/purchasing/inventory/movements/{movement.reference}/"
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["movement_type"], "damaged")
        self.assertEqual(
            detail.data["supporting_document"],
            "https://example.test/loss-proof",
        )

        customer_return = self.client.post(
            "/api/v1/staff/purchasing/inventory/customer-returns/",
            {
                "item": self.item.pk,
                "location": self.source.pk,
                "quantity": "1",
                "reason": "Guest returned unopened item",
                "source_reference": "ORDER-RETURN-1",
                "approved_for_resale": True,
                "idempotency_key": "customer-return-key-one",
            },
            format="json",
        )
        self.assertEqual(customer_return.status_code, 201, customer_return.data)
        repeated_return = self.client.post(
            "/api/v1/staff/purchasing/inventory/customer-returns/",
            {
                "item": self.item.pk,
                "location": self.source.pk,
                "quantity": "1",
                "reason": "Guest returned unopened item",
                "source_reference": "ORDER-RETURN-1",
                "approved_for_resale": True,
                "idempotency_key": "customer-return-key-one",
            },
            format="json",
        )
        self.assertEqual(repeated_return.status_code, 200, repeated_return.data)
        return_record = InventoryCustomerReturn.objects.get(
            reference=customer_return.data["reference"]
        )
        self.assertTrue(return_record.approved_for_resale)
        self.assertEqual(return_record.movement.quantity_in, Decimal("1"))
        self.assertEqual(
            JournalEntry.objects.filter(source_type="inventory_movement").count(),
            2,
        )


class FinanceRecordDeletionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = get_user_model().objects.create_user(
            username="finance-delete-admin",
            password="admin-test-password",
            is_staff=True,
            is_superuser=True,
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}"
        )

    def test_admin_can_list_inactive_accounts_for_removal(self):
        account = FinanceAccount.objects.create(
            code="DEL000",
            name="Inactive account",
            account_type=FinanceAccount.AccountType.EXPENSE,
            is_active=False,
        )

        response = self.client.get("/api/v1/staff/purchasing/finance/accounts/")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(account.pk, {row["id"] for row in response.data})

    def test_account_delete_cascades_journal_and_preserves_other_accounts(self):
        account = FinanceAccount.objects.create(
            code="DEL001",
            name="Deletion target",
            account_type=FinanceAccount.AccountType.EXPENSE,
        )
        other_account = FinanceAccount.objects.create(
            code="DEL002",
            name="Unrelated account",
            account_type=FinanceAccount.AccountType.ASSET,
        )
        entry = JournalEntry.objects.create(
            source_type=JournalEntry.SourceType.MANUAL_TRANSACTION,
            source_id=987654,
            entry_date=timezone.localdate(),
            memo="Deletion test journal",
            created_by=self.admin,
        )
        JournalLine.objects.create(
            entry=entry,
            account=account,
            description="Expense",
            debit_ugx=Decimal("10.00"),
        )
        JournalLine.objects.create(
            entry=entry,
            account=other_account,
            description="Offset",
            credit_ugx=Decimal("10.00"),
        )

        response = self.client.delete(
            f"/api/v1/staff/purchasing/finance/records/account/{account.pk}/",
            {"confirmation": "DELETE"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["linked_records_deleted"], 3)
        self.assertFalse(FinanceAccount.objects.filter(pk=account.pk).exists())
        self.assertTrue(FinanceAccount.objects.filter(pk=other_account.pk).exists())
        self.assertFalse(JournalEntry.objects.filter(pk=entry.pk).exists())
        self.assertFalse(JournalLine.objects.filter(entry_id=entry.pk).exists())

    def test_account_delete_preserves_settings_with_fallback_account(self):
        account = FinanceAccount.objects.create(
            code="DEL003",
            name="Configured account",
            account_type=FinanceAccount.AccountType.EXPENSE,
        )
        settings_row, _ = PurchasingSettings.objects.update_or_create(
            pk=1,
            defaults={
                "inventory_account": account,
                "grni_account": account,
                "payable_account": account,
                "cash_account": account,
                "bank_account": account,
                "expense_account": account,
                "tax_asset_account": account,
            },
        )

        response = self.client.delete(
            f"/api/v1/staff/purchasing/finance/records/account/{account.pk}/",
            {"confirmation": "DELETE"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        settings_row.refresh_from_db()
        self.assertNotEqual(settings_row.expense_account_id, account.pk)
        self.assertEqual(
            FinanceAccount.objects.get(pk=settings_row.expense_account_id).account_type,
            FinanceAccount.AccountType.EXPENSE,
        )

    def test_deletion_requires_superuser_and_explicit_confirmation(self):
        account = FinanceAccount.objects.create(
            code="DEL004",
            name="Protected account",
            account_type=FinanceAccount.AccountType.EXPENSE,
        )
        response = self.client.delete(
            f"/api/v1/staff/purchasing/finance/records/account/{account.pk}/",
            {"confirmation": "NO"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(FinanceAccount.objects.filter(pk=account.pk).exists())

        manager = get_user_model().objects.create_user(
            username="finance-delete-manager",
            password="manager-test-password",
            is_staff=True,
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=manager).key}"
        )
        forbidden = self.client.delete(
            f"/api/v1/staff/purchasing/finance/records/account/{account.pk}/",
            {"confirmation": "DELETE"},
            format="json",
        )
        self.assertEqual(forbidden.status_code, 403)
        self.assertTrue(FinanceAccount.objects.filter(pk=account.pk).exists())
