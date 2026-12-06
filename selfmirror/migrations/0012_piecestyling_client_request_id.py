import uuid

from django.db import migrations, models


def populate_client_request_ids(apps, schema_editor):
    PieceStyling = apps.get_model("selfmirror", "PieceStyling")
    alias = schema_editor.connection.alias

    for piece in PieceStyling.objects.using(alias).filter(
        client_request_id__isnull=True
    ).iterator():
        piece.client_request_id = uuid.uuid4()
        piece.save(update_fields=["client_request_id"])


class Migration(migrations.Migration):

    dependencies = [
        ("selfmirror", "0011_piecestyling_garment_analysis_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="piecestyling",
            name="client_request_id",
            field=models.UUIDField(null=True, blank=True, editable=False),
        ),
        migrations.RunPython(
            populate_client_request_ids,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="piecestyling",
            name="client_request_id",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
