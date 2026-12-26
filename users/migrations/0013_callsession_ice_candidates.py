from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("users", "0012_pushdevice_voip_token")]

    operations = [
        migrations.AddField(
            model_name="callsession",
            name="ice_candidates",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
