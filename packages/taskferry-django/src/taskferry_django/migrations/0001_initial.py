# Generated for the initial durable data used by Taskferry's Django adapter.

import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies: list[tuple[str, str]] = []  # noqa: RUF012

    operations = [  # noqa: RUF012
        migrations.CreateModel(
            name="RateLimitBucket",
            fields=[
                (
                    "key",
                    models.CharField(max_length=255, primary_key=True, serialize=False),
                ),
                (
                    "next_allowed_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                ("version", models.PositiveBigIntegerField(default=0)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"db_table": "taskferry_rate_limit_bucket"},
        ),
    ]
