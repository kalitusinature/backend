from django.db import migrations


ACCOUNTS = (
    ("1000", "Cash on Hand", "asset"),
    ("1010", "Bank", "asset"),
    ("1200", "Inventory", "asset"),
    ("1300", "Purchase Tax Clearing", "asset"),
    ("2100", "Goods Received Not Invoiced", "liability"),
    ("2200", "Accounts Payable", "liability"),
    ("5000", "Operating Purchases", "expense"),
)

GROUPS = (
    "Purchasing Manager",
    "Procurement Officer",
    "Storekeeper",
    "Purchasing Accountant",
)


def create_setup(apps, schema_editor):
    Account = apps.get_model("purchasing", "FinanceAccount")
    Settings = apps.get_model("purchasing", "PurchasingSettings")
    Group = apps.get_model("auth", "Group")
    accounts = {}
    for code, name, account_type in ACCOUNTS:
        account, _ = Account.objects.using(schema_editor.connection.alias).get_or_create(
            code=code,
            defaults={
                "name": name,
                "account_type": account_type,
                "is_active": True,
                "is_system": True,
            },
        )
        accounts[code] = account

    Settings.objects.using(schema_editor.connection.alias).get_or_create(
        pk=1,
        defaults={
            "approval_threshold_ugx": 0,
            "inventory_account_id": accounts["1200"].pk,
            "grni_account_id": accounts["2100"].pk,
            "payable_account_id": accounts["2200"].pk,
            "cash_account_id": accounts["1000"].pk,
            "bank_account_id": accounts["1010"].pk,
            "expense_account_id": accounts["5000"].pk,
            "tax_asset_account_id": accounts["1300"].pk,
        },
    )
    for name in GROUPS:
        Group.objects.using(schema_editor.connection.alias).get_or_create(name=name)


class Migration(migrations.Migration):
    dependencies = [
        ("purchasing", "0002_purchasereturn_invoice_purchasingitem_category_and_more"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(create_setup, migrations.RunPython.noop)]
