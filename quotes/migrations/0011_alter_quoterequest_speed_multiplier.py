from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("quotes", "0010_quoterequestmessage_managed_job_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="quoterequest",
            name="speed_multiplier",
            field=models.DecimalField(
                decimal_places=3,
                default=Decimal("1.000"),
                help_text="The single higher-of multiplier applied to production cost.",
                max_digits=6,
                verbose_name="speed multiplier",
            ),
        ),
    ]
