"""Owner-authorized delivery of user-uploaded and AI-generated images."""

import binascii

from django.db.models import Q
from django.http import FileResponse, Http404
from django.utils.http import urlsafe_base64_decode
from django.views.decorators.http import require_safe
from PIL import Image, UnidentifiedImageError

from selfmirror.models import (
    EvolvedLook,
    GeneratedLook,
    PieceStyling,
    PieceStylingResult,
    StyleConsultation,
)


CONSULTATION_IMAGE_FIELDS = (
    "user_model_photo",
    *(f"{kind}_{index}" for kind in ("top", "bottom", "dress", "shoe", "scarf") for index in range(1, 4)),
)


def _decode_name(encoded_name):
    if not encoded_name or len(encoded_name) > 4096:
        raise Http404
    try:
        padded = encoded_name + ("=" * (-len(encoded_name) % 4))
        name = urlsafe_base64_decode(padded).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise Http404
    if not name or len(name) > 1024 or "\x00" in name:
        raise Http404
    return name


def _consultation_access(request, consultation):
    from selfmirror.views import can_access_consultation
    return can_access_consultation(request, consultation)


def _piece_access(request, piece):
    from selfmirror.views import get_piece_for_request
    return get_piece_for_request(request, piece.pk) is not None


def _find_authorized_field(request, name):
    # Uploaded wardrobe images and the reference photo (one indexed OR query).
    consultation_filter = Q()
    for field_name in CONSULTATION_IMAGE_FIELDS:
        consultation_filter |= Q(**{field_name: name})
    for row in StyleConsultation.objects.filter(consultation_filter).only(
        "id", "user_id", *CONSULTATION_IMAGE_FIELDS
    ):
        if _consultation_access(request, row):
            for field_name in CONSULTATION_IMAGE_FIELDS:
                field_file = getattr(row, field_name)
                if field_file and field_file.name == name:
                    return field_file

    # Main generated wardrobe looks.
    for row in GeneratedLook.objects.filter(generated_image=name).select_related("consultation"):
        if _consultation_access(request, row.consultation):
            return row.generated_image

    # Style Evolution outputs.
    for row in EvolvedLook.objects.filter(evolved_image=name).select_related("generated_look__consultation"):
        if _consultation_access(request, row.generated_look.consultation):
            return row.evolved_image

    # Style My Piece source garment.
    for row in PieceStyling.objects.filter(garment_image=name):
        if _piece_access(request, row):
            return row.garment_image

    # Style My Piece generated outputs.
    for row in PieceStylingResult.objects.filter(generated_image=name).select_related("piece_styling"):
        if _piece_access(request, row.piece_styling):
            return row.generated_image

    raise Http404


@require_safe
def private_media_by_name(request, encoded_name):
    """Serve an image only after resolving an owned object/session record."""
    name = _decode_name(encoded_name)
    field_file = _find_authorized_field(request, name)
    if not field_file:
        raise Http404

    try:
        field_file.open("rb")
        image_format = None
        with Image.open(field_file) as image:
            image_format = (image.format or "JPEG").upper()
            image.verify()
        field_file.seek(0)
    except Exception:
        try:
            field_file.close()
        except Exception:
            pass
        raise Http404

    content_types = {
        "JPEG": ("image/jpeg", "jpg"),
        "JPG": ("image/jpeg", "jpg"),
        "PNG": ("image/png", "png"),
        "WEBP": ("image/webp", "webp"),
        "GIF": ("image/gif", "gif"),
        "BMP": ("image/bmp", "bmp"),
        "TIFF": ("image/tiff", "tiff"),
    }
    content_type, extension = content_types.get(image_format, ("application/octet-stream", "bin"))

    response = FileResponse(
        field_file,
        content_type=content_type,
        as_attachment=request.GET.get("download") == "1",
        filename=f"styriva-image.{extension}",
    )
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["Pragma"] = "no-cache"
    response["Vary"] = "Cookie"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response["Cross-Origin-Resource-Policy"] = "same-origin"
    return response
