from django.db import migrations

DEFAULT_PIECES_PER_BOX = 215


def create_default_row(apps, schema_editor):
    BoxSize = apps.get_model('aidon', 'BoxSize')
    if not BoxSize.objects.exists():
        BoxSize.objects.create(pieces_per_box=DEFAULT_PIECES_PER_BOX)


class Migration(migrations.Migration):

    dependencies = [
        ('aidon', '0004_boxsize'),
    ]

    operations = [
        # Cofnięcie migracji nie usuwa wartości - tabelę i tak usunie cofnięcie 0004.
        migrations.RunPython(create_default_row, migrations.RunPython.noop),
    ]
