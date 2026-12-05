"""Authenticated Cloudinary storage for private user media.

All new media is uploaded with Cloudinary delivery type ``authenticated``.
Browser-facing URLs are routed through Django, where ownership is checked.
The storage can still read legacy public/private assets while they are migrated.
"""

import os
import uuid
import requests
import cloudinary
import cloudinary.uploader

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from django.urls import reverse

from cloudinary_storage.storage import MediaCloudinaryStorage


class AuthenticatedMediaCloudinaryStorage(MediaCloudinaryStorage):
    """Cloudinary storage that never exposes a direct Cloudinary URL to users."""

    DELIVERY_TYPE = "authenticated"
    REQUEST_TIMEOUT = 60

    def _save(self, name, content):
        name = self._normalise_name(name)
        full_name = self._prepend_prefix(name)
        prefix = self._get_prefix().lstrip("/")
        relative_name = full_name[len(prefix):] if prefix and full_name.startswith(prefix) else full_name
        category = os.path.dirname(relative_name).strip("/")

        private_folder = "/".join(
            part for part in (prefix.rstrip("/"), "private_media", category) if part
        )
        public_id = f"{private_folder}/{uuid.uuid4().hex}"
        uploaded_file = UploadedFile(content, name)
        result = cloudinary.uploader.upload(
            uploaded_file,
            public_id=public_id,
            resource_type=self._get_resource_type(name),
            type=self.DELIVERY_TYPE,
            tags=self.TAG,
            overwrite=False,
            invalidate=True,
        )
        return result["public_id"]

    def _signed_delivery_url(self, public_id, delivery_type):
        resource = cloudinary.CloudinaryImage(public_id)
        return resource.build_url(
            type=delivery_type,
            sign_url=True,
            secure=True,
        )

    def _open(self, name, mode="rb"):
        public_id = self._prepend_prefix(name)
        resource_type = self._get_resource_type(name)

        # New assets are authenticated. The other two types support a safe
        # transition period for existing assets while the one-time migration
        # command converts them.
        candidates = (
            ("authenticated", True),
            ("private", True),
            ("upload", False),
        )

        last_error = None
        for delivery_type, signed in candidates:
            if signed:
                url = self._signed_delivery_url(public_id, delivery_type)
            else:
                resource = cloudinary.CloudinaryImage(public_id)
                url = resource.build_url(secure=True)

            try:
                response = requests.get(url, timeout=self.REQUEST_TIMEOUT)
                if response.status_code in (401, 403, 404):
                    last_error = IOError(
                        f"Cloudinary asset unavailable as {delivery_type}: {public_id}"
                    )
                    continue
                response.raise_for_status()
                file_obj = ContentFile(response.content)
                file_obj.name = name
                file_obj.mode = mode
                return file_obj
            except requests.RequestException as exc:
                last_error = exc

        raise IOError(f"Unable to open Cloudinary asset: {public_id}") from last_error

    def url(self, name):
        """Return a Django URL that checks ownership, never a Cloudinary URL."""
        import base64

        token = base64.urlsafe_b64encode(str(name).encode("utf-8"))
        encoded_name = token.decode("ascii").rstrip("=")
        return reverse(
            "private_media_by_name",
            kwargs={"encoded_name": encoded_name},
        )

    def delete(self, name):
        public_id = self._prepend_prefix(name)
        for delivery_type in ("authenticated", "private", "upload"):
            try:
                result = cloudinary.uploader.destroy(
                    public_id,
                    resource_type=self._get_resource_type(name),
                    type=delivery_type,
                    invalidate=True,
                )
                if result.get("result") == "ok":
                    return True
            except Exception:
                continue
        return False

    def exists(self, name):
        try:
            self._open(name).close()
            return True
        except Exception:
            return False

    def size(self, name):
        with self._open(name) as file_obj:
            file_obj.seek(0, 2)
            return file_obj.tell()
