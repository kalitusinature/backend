from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0038_cottage_invoice_email_tracking"),
    ]

    operations = [
        migrations.AddField(
            model_name="lodgereservation",
            name="nightly_rate_ugx",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
    ]
