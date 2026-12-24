# CompraPendiente: compras que faltan por contar a SkarOS. Ver salaz/skaros.py.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('salaz', '0013_change_feed'),
    ]

    operations = [
        migrations.CreateModel(
            name='CompraPendiente',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('purchase_id', models.BigIntegerField(db_index=True)),
                ('created', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'ordering': ['id'],
            },
        ),
    ]
