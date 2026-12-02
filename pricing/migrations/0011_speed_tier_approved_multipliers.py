from decimal import Decimal

from django.db import migrations, models


def seed_approved_speed_multipliers(apps, schema_editor):
    SpeedTier = apps.get_model("pricing", "SpeedTier")
    SpeedTier.objects.filter(key="standard").update(multiplier=Decimal("1.000"))
    SpeedTier.objects.filter(key="faster").update(multiplier=Decimal("1.750"))
    SpeedTier.objects.filter(key="fastest").update(multiplier=Decimal("2.625"))


class Migration(migrations.Migration):

    dependencies = [
        ("pricing", "0010_platform_fee_policy_deprecated_fields"),
    ]

    operations = [
        migrations.AlterField(
            model_name="speedtier",
            name="multiplier",
            field=models.DecimalField(decimal_places=3, default=Decimal("1.000"), max_digits=6),
        ),
        migrations.RunPython(seed_approved_speed_multipliers, migrations.RunPython.noop),
    ]
