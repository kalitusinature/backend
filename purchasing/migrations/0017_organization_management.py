import re

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
from django.utils import timezone


def backfill_position_codes(apps, schema_editor):
    Position = apps.get_model("purchasing", "FinanceJobPosition")
    alias = schema_editor.connection.alias
    used = set()
    for position in Position.objects.using(alias).select_related("department").order_by("pk"):
        base = "{}_{}".format(
            position.department.code,
            re.sub(r"[^A-Z0-9]+", "_", position.name.upper()).strip("_"),
        ).strip("_") or "POSITION"
        base = base[:32].rstrip("_") or "POSITION"
        code = base
        suffix_number = 2
        while code.lower() in used:
            suffix = "_{}".format(suffix_number)
            code = "{}{}".format(base[: 32 - len(suffix)].rstrip("_"), suffix)
            suffix_number += 1
        position.code = code
        position.save(using=alias, update_fields=["code"])
        used.add(code.lower())


class Migration(migrations.Migration):

    dependencies = [
        ("purchasing", "0016_financedepartment_manager_financeemployee_address_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="financedepartment",
            name="description",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="financedepartment",
            name="updated_at",
            field=models.DateTimeField(default=timezone.now),
        ),
        migrations.AddField(
            model_name="financejobposition",
            name="code",
            field=models.CharField(blank=True, max_length=32),
        ),
        migrations.AddField(
            model_name="financejobposition",
            name="job_description",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="financejobposition",
            name="reports_to",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="direct_reports",
                to="purchasing.financejobposition",
            ),
        ),
        migrations.AddField(
            model_name="financejobposition",
            name="updated_at",
            field=models.DateTimeField(default=timezone.now),
        ),
        migrations.RunPython(backfill_position_codes, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="financejobposition",
            name="code",
            field=models.CharField(blank=True, max_length=32, unique=True),
        ),
        migrations.CreateModel(
            name="StaffEmployeeAssignmentHistory",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("previous_department_name", models.CharField(blank=True, max_length=120)),
                ("new_department_name", models.CharField(blank=True, max_length=120)),
                ("previous_position_name", models.CharField(blank=True, max_length=120)),
                ("new_position_name", models.CharField(blank=True, max_length=120)),
                ("reason", models.CharField(blank=True, max_length=255)),
                ("changed_at", models.DateTimeField(default=timezone.now)),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="staff_assignment_changes",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "employee",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="assignment_history",
                        to="purchasing.financeemployee",
                    ),
                ),
                (
                    "new_department",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="new_employee_assignments",
                        to="purchasing.financedepartment",
                    ),
                ),
                (
                    "new_position",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="new_employee_assignments",
                        to="purchasing.financejobposition",
                    ),
                ),
                (
                    "previous_department",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="previous_employee_assignments",
                        to="purchasing.financedepartment",
                    ),
                ),
                (
                    "previous_position",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="previous_employee_assignments",
                        to="purchasing.financejobposition",
                    ),
                ),
            ],
            options={
                "ordering": ["-changed_at", "-id"],
                "indexes": [
                    models.Index(
                        fields=["employee", "-changed_at"],
                        name="purchasing__employe_85bd09_idx",
                    ),
                ],
            },
        ),
    ]
