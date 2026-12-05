from datetime import timedelta
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase

from .models import StaffNotification, StaffNotificationPreference, StaffRolePageGrant
from .notification_services import notify_users
from purchasing.models import (
    FinanceEmployee,
    InventoryLocation,
    InventoryStockMovement,
    PurchasingItem,
    StaffLeaveRequest,
    SystemAnnouncement,
)
from purchasing.notification_events import dispatch_due_reminders, publish_announcement
from purchasing.services import post_inventory_movement


class StaffNotificationCenterTests(APITransactionTestCase):
    def setUp(self):
        self.client = APIClient()
        self.user_model = get_user_model()
        self.employee_user = self.user_model.objects.create_user(
            username="notice-employee",
            password="test-password",
            is_staff=True,
        )
        self.other_user = self.user_model.objects.create_user(
            username="other-notice-employee",
            password="test-password",
            is_staff=True,
        )
        self.employee = FinanceEmployee.objects.create(
            name="Notice Employee",
            employee_number="NT-001",
            user=self.employee_user,
        )
        employee_role, _ = Group.objects.get_or_create(name="Employee")
        StaffRolePageGrant.objects.get_or_create(
            group=employee_role,
            page_id="employee-self-service",
        )
        self.employee_user.groups.add(employee_role)

    def test_inbox_is_owner_scoped_and_mark_read_cannot_change_another_users_row(self):
        own = StaffNotification.objects.create(
            recipient=self.employee_user,
            category=StaffNotification.Category.STAFF,
            title="Your update",
            message="Private employee message",
        )
        other = StaffNotification.objects.create(
            recipient=self.other_user,
            category=StaffNotification.Category.STAFF,
            title="Another update",
            message="Not for this user",
        )
        self.client.force_authenticate(self.employee_user)

        response = self.client.get("/api/v1/staff/notifications/?status=unread")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["unread_count"], 1)
        self.assertEqual([row["id"] for row in response.data["results"]], [own.pk])
        self.assertEqual(
            self.client.post(f"/api/v1/staff/notifications/{other.pk}/read/").status_code,
            404,
        )
        self.assertIsNone(other.read_at)

        read_response = self.client.post(
            f"/api/v1/staff/notifications/{own.pk}/read/"
        )
        self.assertEqual(read_response.status_code, 200)
        own.refresh_from_db()
        self.assertIsNotNone(own.read_at)

    def test_preferences_gate_categories_and_duplicate_events_are_idempotent(self):
        preference = StaffNotificationPreference.objects.create(
            user=self.employee_user,
            enabled_categories=[],
        )
        notify_users(
            [self.employee_user.pk],
            "First",
            "First delivery",
            "first",
            "orders",
            category=StaffNotification.Category.ORDERS,
            event_key="order-event-1",
        )
        self.assertFalse(
            StaffNotification.objects.filter(recipient=self.employee_user).exists()
        )

        preference.enabled_categories = [StaffNotification.Category.ORDERS]
        preference.save(update_fields=("enabled_categories",))
        for title in ("Order update", "Duplicate update"):
            notify_users(
                [self.employee_user.pk],
                title,
                "The same order event",
                "order-event",
                "orders",
                category=StaffNotification.Category.ORDERS,
                event_key="order-event-1",
            )
        rows = StaffNotification.objects.filter(
            recipient=self.employee_user,
            event_key="order-event-1",
        )
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().title, "Order update")

    def test_employee_leave_request_notifies_authorized_managers_and_decision_notifies_employee(self):
        manager_user = self.user_model.objects.create_user(
            username="notice-manager",
            password="test-password",
            is_staff=True,
        )
        manager_role, _ = Group.objects.get_or_create(name="HR Manager")
        StaffRolePageGrant.objects.get_or_create(
            group=manager_role,
            page_id="staff-requests",
        )
        manager_user.groups.add(manager_role)
        superuser = self.user_model.objects.create_superuser(
            username="notice-superadmin",
            password="test-password",
        )
        unrelated_user = self.user_model.objects.create_user(
            username="unrelated-notice-user",
            password="test-password",
            is_staff=True,
        )
        self.client.force_authenticate(self.employee_user)
        start = timezone.localdate() + timedelta(days=5)
        response = self.client.post(
            "/api/v1/staff/purchasing/employee-self-service/leave-requests/",
            {
                "leave_type": "annual",
                "start_date": start.isoformat(),
                "end_date": (start + timedelta(days=2)).isoformat(),
                "reason": "Family commitment",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        leave = StaffLeaveRequest.objects.get(pk=response.data["id"])
        manager_notice = StaffNotification.objects.get(
            recipient=manager_user,
            event_key=f"leave-request-submitted-{leave.pk}",
        )
        self.assertEqual(manager_notice.category, StaffNotification.Category.APPROVALS)
        self.assertEqual(
            manager_notice.action_url,
            f"/?page=staff&leave_request={leave.pk}",
        )
        self.assertTrue(
            StaffNotification.objects.filter(
                recipient=superuser,
                event_key=f"leave-request-submitted-{leave.pk}",
            ).exists()
        )
        self.assertFalse(
            StaffNotification.objects.filter(recipient=unrelated_user).exists()
        )

        self.client.force_authenticate(manager_user)
        decision = self.client.post(
            f"/api/v1/staff/purchasing/staff-management/leave-requests/{leave.pk}/decision/",
            {"status": "approved", "comments": "Approved"},
            format="json",
        )
        self.assertEqual(decision.status_code, 200, decision.data)
        self.assertTrue(
            StaffNotification.objects.filter(
                recipient=self.employee_user,
                related_type="leave_request",
                related_id=str(leave.pk),
                title="Leave request approved",
            ).exists()
        )

    def test_announcement_only_reaches_selected_active_employee_accounts(self):
        announcement = SystemAnnouncement.objects.create(
            title="Safety update",
            message="Read the updated safety procedure.",
            audience=SystemAnnouncement.Audience.EMPLOYEES,
            published_by=self.employee_user,
        )
        announcement.employees.add(self.employee)

        self.assertTrue(publish_announcement(announcement.pk))
        self.assertTrue(
            StaffNotification.objects.filter(
                recipient=self.employee_user,
                event_key=f"announcement-{announcement.pk}",
            ).exists()
        )
        self.assertFalse(
            StaffNotification.objects.filter(
                recipient=self.other_user,
                event_key=f"announcement-{announcement.pk}",
            ).exists()
        )
        announcement.refresh_from_db()
        self.assertIsNotNone(announcement.dispatched_at)

    def test_announcement_api_requires_settings_access_and_validates_targeting(self):
        self.client.force_authenticate(self.employee_user)
        denied = self.client.post(
            "/api/v1/staff/purchasing/announcements/",
            {"title": "Safety update", "message": "Read the procedure."},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)

        publisher = self.user_model.objects.create_user(
            username="announcement-publisher",
            password="test-password",
            is_staff=True,
        )
        settings_role, _ = Group.objects.get_or_create(name="Announcement Publisher")
        StaffRolePageGrant.objects.get_or_create(
            group=settings_role,
            page_id="settings",
        )
        publisher.groups.add(settings_role)
        self.client.force_authenticate(publisher)

        invalid_target = self.client.post(
            "/api/v1/staff/purchasing/announcements/",
            {
                "title": "Safety update",
                "message": "Read the procedure.",
                "audience": "employees",
                "employee_ids": [self.employee.pk + 1000],
            },
            format="json",
        )
        self.assertEqual(invalid_target.status_code, 400)
        self.assertFalse(SystemAnnouncement.objects.exists())

        response = self.client.post(
            "/api/v1/staff/purchasing/announcements/",
            {
                "title": "Safety update",
                "message": "Read the procedure.",
                "audience": "employees",
                "employee_ids": [self.employee.pk],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(
            StaffNotification.objects.filter(
                recipient=self.employee_user,
                event_key=f"announcement-{response.data['id']}",
            ).exists()
        )

    def test_low_stock_alert_suppresses_repeats_until_stock_is_replenished(self):
        inventory_user = self.user_model.objects.create_user(
            username="inventory-notification-user",
            password="test-password",
            is_staff=True,
        )
        inventory_role, _ = Group.objects.get_or_create(
            name="Inventory Notification Test Role"
        )
        StaffRolePageGrant.objects.get_or_create(
            group=inventory_role,
            page_id="products",
        )
        inventory_user.groups.add(inventory_role)
        item = PurchasingItem.objects.create(
            name="Alert Test Flour",
            category="Dry goods",
            unit_of_measure="kg",
            reorder_level=Decimal("5"),
        )
        location, _ = InventoryLocation.objects.get_or_create(
            code="ALERT-TEST",
            defaults={"name": "Alert Test Store", "location_type": "store"},
        )

        def movement(movement_type, quantity_in="0", quantity_out="0", source_id=""):
            return post_inventory_movement(
                item=item,
                location=location,
                movement_type=movement_type,
                quantity_in=Decimal(quantity_in),
                quantity_out=Decimal(quantity_out),
                unit_cost_ugx=Decimal("100"),
                actor=inventory_user,
                source_type="notification-test",
                source_id=source_id,
            )

        with (
            patch(
                "purchasing.services.purchasing_settings",
                return_value=SimpleNamespace(
                    expense_account=None,
                    inventory_account=None,
                ),
            ),
            patch("purchasing.services.create_journal_entry"),
        ):
            movement(
                InventoryStockMovement.MovementType.OPENING,
                quantity_in="10",
                source_id="opening",
            )
            movement(
                InventoryStockMovement.MovementType.ISSUE,
                quantity_out="6",
                source_id="issue-1",
            )
            movement(
                InventoryStockMovement.MovementType.ISSUE,
                quantity_out="1",
                source_id="issue-2",
            )
            self.assertEqual(
                StaffNotification.objects.filter(
                    recipient=inventory_user,
                    title="Low stock alert",
                ).count(),
                1,
            )
            movement(
                InventoryStockMovement.MovementType.RECEIPT,
                quantity_in="4",
                source_id="receipt",
            )
            movement(
                InventoryStockMovement.MovementType.ISSUE,
                quantity_out="3",
                source_id="issue-3",
            )
            alerts = StaffNotification.objects.filter(
                recipient=inventory_user,
                title="Low stock alert",
            )
        self.assertEqual(alerts.count(), 2)
        self.assertEqual(alerts.values("event_key").distinct().count(), 2)

    def test_old_pending_leave_request_generates_reminder_once(self):
        manager_user = self.user_model.objects.create_user(
            username="reminder-manager",
            password="test-password",
            is_staff=True,
        )
        manager_role, _ = Group.objects.get_or_create(name="Payroll Officer")
        StaffRolePageGrant.objects.get_or_create(
            group=manager_role,
            page_id="staff-requests",
        )
        manager_user.groups.add(manager_role)
        leave = StaffLeaveRequest.objects.create(
            employee=self.employee,
            leave_type=StaffLeaveRequest.LeaveType.ANNUAL,
            start_date=timezone.localdate() + timedelta(days=3),
            end_date=timezone.localdate() + timedelta(days=4),
            reason="Planned leave",
        )
        initial = StaffNotification.objects.create(
            recipient=manager_user,
            category=StaffNotification.Category.APPROVALS,
            title="Leave request received",
            message="Initial event",
            related_type="leave_request",
            related_id=str(leave.pk),
        )
        StaffNotification.objects.filter(pk=initial.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )

        dispatch_due_reminders()
        dispatch_due_reminders()
        reminders = StaffNotification.objects.filter(
            recipient=manager_user,
            related_type="leave_request",
            related_id=str(leave.pk),
            title="Pending leave approval",
        )
        self.assertEqual(reminders.count(), 1)

    def test_management_command_publishes_due_announcements(self):
        announcement = SystemAnnouncement.objects.create(
            title="Scheduled safety update",
            message="Review the new procedure.",
            audience=SystemAnnouncement.Audience.EMPLOYEES,
            published_by=self.employee_user,
        )
        announcement.employees.add(self.employee)

        output = StringIO()
        call_command("dispatch_notification_reminders", stdout=output)

        self.assertIn("1 announcements published", output.getvalue())
        self.assertTrue(
            StaffNotification.objects.filter(
                recipient=self.employee_user,
                event_key=f"announcement-{announcement.pk}",
            ).exists()
        )
