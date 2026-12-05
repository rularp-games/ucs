from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('rg', '0005_sample_types'),
    ]

    operations = [
        migrations.AddField(
            model_name='game',
            name='radio',
            field=models.CharField(blank=True, default='', max_length=32, verbose_name='радио'),
        ),
        migrations.AddField(
            model_name='game',
            name='radio_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='радио включено'),
        ),
    ]
