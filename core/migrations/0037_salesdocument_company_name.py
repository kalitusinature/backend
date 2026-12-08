from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0036_order_public_request_id_alter_order_order_type"),
    ]

    operations = [
        migrations.AddField(
            model_name="salesdocument",
            name="company_name",
            field=models.CharField(blank=True, max_length=160),
        ),
    ]
