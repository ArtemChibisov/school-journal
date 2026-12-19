from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0008_notificationevent_email_claim"),
    ]

    operations = [
        migrations.CreateModel(
            name="TelegramUpdate",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("update_id", models.BigIntegerField(unique=True)),
                ("received_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ],
        ),
    ]
