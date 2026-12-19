from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0047_remove_customerreview_review_target_matches_source_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="salesdocument",
            name="category",
            field=models.CharField(
                choices=[
                    ("menu", "Menu"),
                    ("cottage", "Cottage"),
                    ("others", "Others"),
                ],
                db_index=True,
                max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="salesdocument",
            name="booking_details",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
