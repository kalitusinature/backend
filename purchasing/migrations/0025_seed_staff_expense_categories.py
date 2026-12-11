from django.db import migrations


STAFF_EXPENSE_CATEGORIES = (
    ("Bar", "STAFF-EXP-BAR"),
    ("Kitchen", "STAFF-EXP-KITCHEN"),
    ("Maintenance", "STAFF-EXP-MAINTENANCE"),
    ("Staff", "STAFF-EXP-STAFF"),
    ("Animal", "STAFF-EXP-ANIMAL"),
    ("Utilities", "STAFF-EXP-UTILITIES"),
)


def seed_staff_expense_categories(apps, schema_editor):
    database = schema_editor.connection.alias
    FinanceAccount = apps.get_model("purchasing", "FinanceAccount")
    FinanceExpenseCategory = apps.get_model("purchasing", "FinanceExpenseCategory")
    account = FinanceAccount.objects.using(database).get(
        code="5000",
        account_type="expense",
    )

    for name, code in STAFF_EXPENSE_CATEGORIES:
        FinanceExpenseCategory.objects.using(database).get_or_create(
            code=code,
            defaults={
                "name": name,
                "account_id": account.pk,
                "is_active": True,
            },
        )


class Migration(migrations.Migration):
    dependencies = [
        ("purchasing", "0024_alter_journalentry_source_type"),
    ]

    operations = [
        migrations.RunPython(
            seed_staff_expense_categories,
            migrations.RunPython.noop,
        ),
    ]
