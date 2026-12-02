from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from zipfile import ZipFile
from xml.etree import ElementTree

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Sum
from django.test import TestCase
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from core.models import Category, Order, OrderItem, Product
from .models import (
    FinanceAccount,
    GoodsReceipt,
    InventoryCustomerReturn,
    InventoryStockBalance,
    InventoryStockBatch,
    InventoryLocation,
    InventoryStockMovement,
    InventoryStockTransfer,
    JournalEntry,
    PurchaseOrder,
    PurchasingItem,
    StockAdjustmentRecord,
    Supplier,
    SupplierInvoice,
)
from .serializers import invoice_outstanding
from .services import post_inventory_movement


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

        reversal = self.client.post(
            f"/api/v1/staff/purchasing/payments/{payment_id}/reverse/",
            {"reason": "Duplicate bank confirmation"},
            format="json",
        )
        self.assertEqual(reversal.status_code, 200, reversal.data)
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
