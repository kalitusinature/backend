from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from core.models import StaffRolePageGrant
from .models import (
    FinanceAccount,
    FinanceEmployee,
    PayrollAttendance,
    PayrollLine,
    StaffTask,
)


TASKS_URL = "/api/v1/staff/purchasing/staff-tasks/"
PAYROLL_PREVIEW_URL = "/api/v1/staff/purchasing/finance/payroll/preview/"
PAYROLL_URL = "/api/v1/staff/purchasing/finance/payroll/"


class StaffTaskApiTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(
            username="task-manager",
            password="manager-test-password",
            is_staff=True,
        )
        self.employee_user = user_model.objects.create_user(
            username="task-employee",
            password="employee-test-password",
            is_staff=True,
        )
        self.other_employee_user = user_model.objects.create_user(
            username="other-task-employee",
            password="employee-test-password",
            is_staff=True,
        )
        self.superadmin = user_model.objects.create_superuser(
            username="task-superadmin",
            email="task-superadmin@example.com",
            password="superadmin-test-password",
        )
        self.manager_group = self._grant_pages("Manager", "tasks", "payroll")
        self.employee_group = self._grant_pages("Employee", "tasks")
        self.manager.groups.add(self.manager_group)
        self.employee_user.groups.add(self.employee_group)
        self.other_employee_user.groups.add(self.employee_group)
        self.employee = FinanceEmployee.objects.create(
            name="Task Employee",
            employee_number="TASK-001",
            user=self.employee_user,
            basic_salary_ugx=Decimal("600000.00"),
            pay_basis=FinanceEmployee.PayBasis.MONTHLY,
            scheduled_weekdays=list(range(7)),
        )
        self.other_employee = FinanceEmployee.objects.create(
            name="Other Employee",
            employee_number="TASK-002",
            user=self.other_employee_user,
            basic_salary_ugx=Decimal("480000.00"),
            pay_basis=FinanceEmployee.PayBasis.MONTHLY,
            scheduled_weekdays=list(range(7)),
        )
        self.manager_client = self._client_for(self.manager)
        self.employee_client = self._client_for(self.employee_user)
        self.other_employee_client = self._client_for(self.other_employee_user)
        self.superadmin_client = self._client_for(self.superadmin)

    def _grant_pages(self, role_name, *page_ids):
        group, _ = Group.objects.get_or_create(name=role_name)
        for page_id in page_ids:
            StaffRolePageGrant.objects.get_or_create(
                group=group,
                page_id=page_id,
            )
        return group

    def _client_for(self, user):
        client = APIClient()
        token, _ = Token.objects.get_or_create(user=user)
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        return client

    def _create_task(self, visible=False):
        return self.manager_client.post(
            TASKS_URL,
            {
                "title": "Prepare the dining area",
                "description": "Set tables and check the service supplies.",
                "employee_id": self.employee.pk,
                "due_date": "2026-04-15",
                "allotted_hours": "2",
                "visible_to_employees": visible,
            },
            format="json",
        )

    def _record_april_attendance(self):
        for day in range(1, 31):
            PayrollAttendance.objects.create(
                employee=self.employee,
                work_date=date(2026, 4, day),
                status=PayrollAttendance.Status.PRESENT,
                worked_hours=Decimal("8"),
                created_by=self.manager,
                updated_by=self.manager,
            )

    def test_hidden_tasks_are_only_listed_for_assignee_and_management(self):
        hidden = self._create_task(visible=False)
        self.assertEqual(hidden.status_code, 201, hidden.data)
        self.assertEqual(
            [row["id"] for row in self.employee_client.get(TASKS_URL).data["tasks"]],
            [hidden.data["id"]],
        )
        self.assertEqual(
            self.other_employee_client.get(TASKS_URL).data["tasks"],
            [],
        )

        visible = self._create_task(visible=True)
        self.assertEqual(visible.status_code, 201, visible.data)
        self.assertEqual(
            [row["id"] for row in self.other_employee_client.get(TASKS_URL).data["tasks"]],
            [visible.data["id"]],
        )
        self.assertFalse(
            self.other_employee_client.get(TASKS_URL).data["tasks"][0]["can_complete"]
        )

    def test_review_and_superadmin_approved_task_deduction_posts_once(self):
        created = self._create_task()
        self.assertEqual(created.status_code, 201, created.data)
        task_id = created.data["id"]

        submitted = self.employee_client.post(
            f"{TASKS_URL}{task_id}/complete/",
            {"comment": "Tables set and supplies checked."},
            format="json",
        )
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data["status"], StaffTask.Status.SUBMITTED)
        self.assertEqual(submitted.data["completion_comment"], "Tables set and supplies checked.")

        rejected = self.manager_client.post(
            f"{TASKS_URL}{task_id}/reject/",
            {"comment": "Please also verify the outdoor tables."},
            format="json",
        )
        self.assertEqual(rejected.status_code, 200, rejected.data)
        self.assertTrue(rejected.data["payroll_review_candidate"])
        self.assertEqual(rejected.data["review_comment"], "Please also verify the outdoor tables.")

        self._record_april_attendance()
        preview_input = {
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "employee_ids": [self.employee.pk],
        }
        before_approval = self.manager_client.post(
            PAYROLL_PREVIEW_URL,
            preview_input,
            format="json",
        )
        self.assertEqual(before_approval.status_code, 200, before_approval.data)
        self.assertEqual(before_approval.data["lines"][0]["task_deduction_ugx"], "0.00")

        unauthorized = self.manager_client.post(
            f"{TASKS_URL}{task_id}/approve-deduction/",
            {},
            format="json",
        )
        self.assertEqual(unauthorized.status_code, 403, unauthorized.data)

        approved_deduction = self.superadmin_client.post(
            f"{TASKS_URL}{task_id}/approve-deduction/",
            {},
            format="json",
        )
        self.assertEqual(approved_deduction.status_code, 200, approved_deduction.data)
        self.assertTrue(approved_deduction.data["deduction_approved"])
        self.assertEqual(approved_deduction.data["deduction_amount_ugx"], "5000.00")
        StaffTask.objects.create(
            title="Confirmed task is not deducted",
            employee=self.employee,
            due_date=date(2026, 4, 16),
            allotted_hours=Decimal("3"),
            status=StaffTask.Status.CONFIRMED,
            deduction_approved_at=timezone.now(),
            deduction_approved_by=self.superadmin,
            created_by=self.manager,
        )

        preview = self.manager_client.post(PAYROLL_PREVIEW_URL, preview_input, format="json")
        self.assertEqual(preview.status_code, 200, preview.data)
        line = preview.data["lines"][0]
        self.assertEqual(line["task_deduction_ugx"], "5000.00")
        self.assertEqual(line["deductions_ugx"], "5000.00")
        self.assertEqual(line["net_salary_ugx"], "595000.00")
        self.assertEqual(line["task_deductions"][0]["task_id"], task_id)

        expense = FinanceAccount.objects.get(code="5000")
        liability = FinanceAccount.objects.filter(
            account_type=FinanceAccount.AccountType.LIABILITY
        ).first()
        posted = self.manager_client.post(
            PAYROLL_URL,
            {
                **preview_input,
                "name": "April task payroll",
                "salary_expense_account_id": expense.pk,
                "salary_liability_account_id": liability.pk,
                "preview_hash": preview.data["preview_hash"],
            },
            format="json",
        )
        self.assertEqual(posted.status_code, 201, posted.data)
        task = StaffTask.objects.get(pk=task_id)
        self.assertEqual(task.payroll_line.employee_id, self.employee.pk)
        self.assertEqual(
            PayrollLine.objects.get(pk=task.payroll_line_id).calculation_snapshot[
                "task_deduction_ugx"
            ],
            "5000.00",
        )
