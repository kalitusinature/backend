from django.db import migrations


ROLE_NAMES = (
    "Admin",
    "Administrator",
    "Manager",
    "Purchasing Manager",
    "Employee",
    "HR Manager",
    "Payroll Officer",
    "Procurement Officer",
    "Storekeeper",
    "Purchasing Accountant",
)


def add_tasks_page_grants(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Grant = apps.get_model("core", "StaffRolePageGrant")
    database = schema_editor.connection.alias
    for role_name in ROLE_NAMES:
        role = Group.objects.using(database).filter(name=role_name).first()
        if role:
            Grant.objects.using(database).get_or_create(
                group_id=role.pk,
                page_id="tasks",
            )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0030_staffreservationread"),
    ]

    operations = [
        migrations.RunPython(add_tasks_page_grants, migrations.RunPython.noop),
    ]
