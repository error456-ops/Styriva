import hashlib
import os
import tempfile
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.core.files.storage import default_storage


CACHE_DIR = os.path.join(tempfile.gettempdir(), "styriva_image_cache")


def _download(url):
    """Download a URL once and return the local cached file path."""

    os.makedirs(CACHE_DIR, exist_ok=True)

    extension = os.path.splitext(urlparse(url).path)[1] or ".jpg"

    cached_path = os.path.join(
        CACHE_DIR,
        hashlib.sha256(url.encode("utf-8")).hexdigest() + extension,
    )

    if os.path.isfile(cached_path):
        return cached_path

    response = requests.get(url, timeout=60)
    response.raise_for_status()

    with open(cached_path, "wb") as f:
        f.write(response.content)

    return cached_path


def local_path(source):
    """
    Return a real local file path for any of these:
      - a Django file field (e.g. consultation.top_1)
      - a Cloudinary / http(s) URL
      - a storage name (e.g. "tops/abc.jpg")
      - an ordinary local file path

    Cloudinary files have no local path, so they are downloaded
    to a temp cache first.
    """

    if source is None:
        return None

    # Django FieldFile: read through the configured storage backend. For
    # authenticated Cloudinary assets this uses a server-side signed request;
    # it never asks the browser-facing .url property for a public CDN URL.
    if hasattr(source, "storage") and hasattr(source, "name"):
        if not source.name:
            return None

        cache_key = hashlib.sha256(
            f"{source.storage.__class__.__name__}:{source.name}".encode("utf-8")
        ).hexdigest()
        cached_path = os.path.join(CACHE_DIR, cache_key + ".img")
        os.makedirs(CACHE_DIR, exist_ok=True)

        if os.path.isfile(cached_path):
            return cached_path

        with source.open("rb") as stored_file:
            with open(cached_path, "wb") as destination:
                for chunk in iter(lambda: stored_file.read(1024 * 1024), b""):
                    destination.write(chunk)
        return cached_path

    value = str(source)

    if value.startswith(("http://", "https://")):
        return _download(value)

    if os.path.isfile(value):
        return value

    media_candidate = os.path.join(settings.MEDIA_ROOT, value)

    if os.path.isfile(media_candidate):
        return media_candidate

    # A storage name must be read server-side through the storage backend.
    # Never fetch default_storage.url() here: that URL is a browser-facing
    # owner-authorized route and has no worker session cookie.
    try:
        cache_key = hashlib.sha256(
            f"{default_storage.__class__.__name__}:{value}".encode("utf-8")
        ).hexdigest()
        cached_path = os.path.join(CACHE_DIR, cache_key + ".img")
        os.makedirs(CACHE_DIR, exist_ok=True)
        if os.path.isfile(cached_path):
            return cached_path
        with default_storage.open(value, "rb") as stored_file:
            with open(cached_path, "wb") as destination:
                for chunk in iter(lambda: stored_file.read(1024 * 1024), b""):
                    destination.write(chunk)
        return cached_path
    except Exception:
        return value
