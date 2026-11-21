import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('ls', '0009_game_pause'),
    ]

    operations = [
        migrations.AddField(
            model_name='darkentry',
            name='returned_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='фактический возврат'),
        ),
        migrations.AlterField(
            model_name='player',
            name='cards',
            field=models.PositiveIntegerField(default=0, verbose_name='ошибочные допуски'),
        ),
        migrations.AlterField(
            model_name='player',
            name='radio_level',
            field=models.PositiveSmallIntegerField(default=0, verbose_name='рация прежних игр (не используется)'),
        ),
        migrations.AlterField(
            model_name='purchase',
            name='kind',
            field=models.CharField(choices=[('self', 'О себе (прежние игры)'), ('flight', 'О звене'), ('program', 'О программе (прежние игры)'), ('archive', 'Архив'), ('radio', 'Запрос физической рации'), ('extract', 'Перехват чужого буфера')], max_length=16),
        ),
        migrations.AlterField(
            model_name='taskattempt',
            name='card',
            field=models.BooleanField(default=False, verbose_name='ошибочный допуск за отказ'),
        ),
        migrations.CreateModel(
            name='RadioLoan',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('pending', 'запрошена'), ('issued', 'выдана'), ('returned', 'возвращена'), ('cancelled', 'запрос отменён')], default='pending', max_length=16, verbose_name='статус')),
                ('paid', models.BooleanField(default=True, verbose_name='за ошибочный допуск')),
                ('requested_at', models.DateTimeField(default=django.utils.timezone.now, verbose_name='запрос')),
                ('issued_at', models.DateTimeField(blank=True, null=True, verbose_name='выдана')),
                ('closed_at', models.DateTimeField(blank=True, null=True, verbose_name='закрыта')),
                ('player', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='radio_loans', to='ls.player')),
                ('returned_entry', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='radio_returns', to='ls.darkentry', verbose_name='возврат группы')),
            ],
            options={
                'ordering': ['requested_at', 'id'],
                'indexes': [models.Index(fields=['status', 'requested_at'], name='ls_radio_status_idx')],
                'constraints': [models.UniqueConstraint(condition=models.Q(('status__in', ('pending', 'issued'))), fields=('player',), name='ls_one_active_radio_per_player')],
            },
        ),
    ]
