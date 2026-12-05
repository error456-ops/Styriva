"""One-time migration of existing Cloudinary media to authenticated delivery.

Run only after deploying the authenticated storage and private-media view:
    python manage.py secure_cloudinary_media --confirm

Each old public asset is copied to a new authenticated public ID, every
Django field reference is updated, and only then is the old public asset
invalidated/deleted. The command is safe to rerun; already-authenticated
assets and assets under the private_media prefix are skipped.
"""

import uuid

import cloudinary.api
import cloudinary.uploader
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import ImageField

from selfmirror.models import (
    EvolvedLook,
    GeneratedLook,
    PieceStyling,
    PieceStylingResult,
    StyleConsultation,
)


MODELS = (
    StyleConsultation,
    GeneratedLook,
    EvolvedLook,
    PieceStyling,
    PieceStylingResult,
)


class Command(BaseCommand):
    help = "Convert existing STYRIVA Cloudinary images to authenticated delivery."

    def add_arguments(self, parser):
        parser.add_argument("--confirm", action="store_true")
        parser.add_argument("--limit", type=int, default=0, help="Maximum unique assets to migrate; 0 means all.")

    def handle(self, *args, **options):
        if not options["confirm"]:
            raise CommandError("This changes Cloudinary delivery types. Re-run with --confirm after taking a backup.")

        storage = default_storage
        if not hasattr(storage, "_prepend_prefix"):
            raise CommandError("The configured default storage is not the STYRIVA authenticated Cloudinary storage.")

        field_refs = {}
        for model in MODELS:
            for field in model._meta.get_fields():
                if isinstance(field, ImageField):
                    for name in model.objects.exclude(**{f"{field.name}__isnull": True}).exclude(**{field.name: ""}).values_list(field.name, flat=True).distinct():
                        if name:
                            field_refs.setdefault(name, []).append((model, field.name))

        private_prefix = storage._prepend_prefix("private_media/")
        migrated = 0
        skipped = 0
        failed = []
        limit = options["limit"]

        for old_name, references in field_refs.items():
            if limit and migrated >= limit:
                break

            old_public_id = storage._prepend_prefix(old_name)
            if old_public_id.startswith(private_prefix):
                skipped += 1
                continue

            try:
                asset = None
                current_type = None
                lookup_errors = []
                for delivery_type in ("upload", "private", "authenticated"):
                    try:
                        asset = cloudinary.api.resource(
                            old_public_id,
                            resource_type="image",
                            type=delivery_type,
                        )
                        current_type = delivery_type
                        break
                    except Exception as lookup_error:
                        lookup_errors.append(lookup_error)

                if asset is None:
                    raise RuntimeError(
                        f"Could not locate asset in upload/private/authenticated delivery types: {lookup_errors[-1]}"
                    )

                if current_type == "authenticated":
                    skipped += 1
                    continue

                with storage.open(old_name, "rb") as old_file:
                    new_public_id = storage._prepend_prefix(
                        f"private_media/{uuid.uuid4().hex}"
                    )
                    uploaded = cloudinary.uploader.upload(
                        old_file,
                        public_id=new_public_id,
                        resource_type="image",
                        type="authenticated",
                        overwrite=False,
                        invalidate=True,
                    )

                replacement_name = uploaded["public_id"]
                if not replacement_name:
                    raise RuntimeError("Cloudinary did not return a replacement public ID.")

                # Update every database reference before removing the old asset.
                # If deletion fails, restore the old references and remove the
                # replacement so we never silently leave a public copy orphaned.
                try:
                    with transaction.atomic():
                        for model, field_name in references:
                            model.objects.filter(**{field_name: old_name}).update(
                                **{field_name: replacement_name}
                            )

                    destroyed = cloudinary.uploader.destroy(
                        old_public_id,
                        resource_type="image",
                        type=current_type,
                        invalidate=True,
                    )
                    if destroyed.get("result") != "ok":
                        raise RuntimeError(
                            f"old asset deletion returned {destroyed.get('result')!r}"
                        )
                except Exception:
                    with transaction.atomic():
                        for model, field_name in references:
                            model.objects.filter(**{field_name: replacement_name}).update(
                                **{field_name: old_name}
                            )
                    cloudinary.uploader.destroy(
                        replacement_name,
                        resource_type="image",
                        type="authenticated",
                        invalidate=True,
                    )
                    raise

                migrated += 1
                self.stdout.write(self.style.SUCCESS(f"Secured {old_name}"))

            except Exception as exc:
                failed.append(f"{old_name}: {exc}")

        self.stdout.write(f"Migrated: {migrated}; skipped: {skipped}; failed: {len(failed)}")
        for error in failed:
            self.stderr.write(self.style.ERROR(error))

        if failed:
            raise CommandError("Some assets need attention. Review the errors above and rerun after resolving them.")
