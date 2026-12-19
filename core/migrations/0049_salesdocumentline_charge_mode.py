from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0048_salesdocument_others_category"),
    ]

    operations = [
        migrations.AddField(
            model_name="salesdocumentline",
            name="charge_mode",
            field=models.CharField(
                choices=[
                    ("quantity", "Quantity"),
                    ("days_nights", "Days/Nights"),
                    ("one_time", "One-time"),
                ],
                default="quantity",
                max_length=16,
            ),
        ),
    ]
