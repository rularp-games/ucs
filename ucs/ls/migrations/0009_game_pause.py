from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('ls', '0008_fire_grant_evade_snapshot'),
    ]

    operations = [
        migrations.AddField(
            model_name='game',
            name='paused_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='пауза с'),
        ),
    ]
