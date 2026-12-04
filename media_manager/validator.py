"""Strict validation and safe normalization for user-supplied raster images."""
from io import BytesIO
from pathlib import Path
import warnings

from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError


class Validator:
    """Validate uploads by content, fully decode them, then re-encode safely."""

    ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
    FORMAT_BY_EXTENSION = {
        ".jpg": "JPEG",
        ".jpeg": "JPEG",
        ".png": "PNG",
        ".webp": "WEBP",
    }
    MAX_FILE_SIZE = 10 * 1024 * 1024
    MIN_WIDTH = 200
    MIN_HEIGHT = 200
    MAX_WIDTH = 12_000
    MAX_HEIGHT = 12_000
    MAX_PIXELS = 40_000_000

    def _is_uploaded_file(self, file):
        return all(hasattr(file, attr) for attr in ("name", "size", "read", "seek"))

    @staticmethod
    def _reset(file):
        try:
            file.seek(0)
        except (AttributeError, OSError, ValueError):
            pass

    def file_exists(self, file):
        if file is None:
            return False
        if self._is_uploaded_file(file):
            return True
        try:
            return Path(file).is_file()
        except (TypeError, ValueError, OSError):
            return False

    def _name(self, file):
        return file.name if self._is_uploaded_file(file) else str(file)

    def extension_allowed(self, file):
        try:
            return Path(self._name(file)).suffix.lower() in self.ALLOWED_EXTENSIONS
        except (TypeError, ValueError):
            return False

    def file_size(self, file):
        try:
            return int(file.size) if self._is_uploaded_file(file) else Path(file).stat().st_size
        except (OSError, TypeError, ValueError, AttributeError):
            return -1

    def file_size_allowed(self, file):
        size = self.file_size(file)
        return 0 < size <= self.MAX_FILE_SIZE

    def _open(self, file):
        self._reset(file)
        return Image.open(file)

    def validate(self, file):
        """Return (valid, message); do not trust client MIME type or filename."""
        if file is None:
            return False, "No file was provided."
        if not self.file_exists(file):
            return False, "File does not exist."
        if not self.extension_allowed(file):
            return False, "Unsupported image extension. Use JPG, PNG or WEBP."

        size = self.file_size(file)
        if size <= 0:
            return False, "The image file is empty."
        if size > self.MAX_FILE_SIZE:
            return False, "Each image must be 10 MB or smaller."

        expected_format = self.FORMAT_BY_EXTENSION[Path(self._name(file)).suffix.lower()]
        try:
            # Treat Pillow's decompression-bomb warning as a rejection.
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with self._open(file) as image:
                    if image.format != expected_format:
                        return False, "The image content does not match its file extension."

                    width, height = image.size
                    if width < self.MIN_WIDTH or height < self.MIN_HEIGHT:
                        return False, "Image dimensions are too small. Minimum size is 200x200 pixels."
                    if (
                        width > self.MAX_WIDTH
                        or height > self.MAX_HEIGHT
                        or width * height > self.MAX_PIXELS
                    ):
                        return False, "Image dimensions are too large. Maximum size is 40 megapixels."
                    if getattr(image, "n_frames", 1) != 1:
                        return False, "Animated images are not supported. Please upload a still image."
                    image.verify()

                # verify() checks file structure; load() forces full pixel decoding.
                with self._open(file) as image:
                    image.load()
                    if image.size[0] * image.size[1] > self.MAX_PIXELS:
                        return False, "Image dimensions are too large. Maximum size is 40 megapixels."

            return True, "Validation passed."
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            return False, "Image dimensions are too large to process safely."
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
            return False, "Image is corrupted or unreadable."
        except Exception:
            return False, "Image could not be safely validated."
        finally:
            self._reset(file)

    def sanitize(self, file):
        """Decode and re-encode to a fresh raster, stripping EXIF and metadata."""
        valid, message = self.validate(file)
        if not valid:
            raise ValueError(message)

        extension = Path(self._name(file)).suffix.lower()
        image_format = self.FORMAT_BY_EXTENSION[extension]
        normalized = None
        try:
            with self._open(file) as source:
                source.load()
                # Apply camera orientation, then work on a detached image.
                oriented = ImageOps.exif_transpose(source)
                normalized = oriented.copy()
                if oriented is not source:
                    oriented.close()

            if normalized.width * normalized.height > self.MAX_PIXELS:
                raise ValueError("Image dimensions are too large to process safely.")

            if image_format == "JPEG":
                if normalized.mode not in ("RGB", "L"):
                    if "A" in normalized.getbands():
                        rgba = normalized.convert("RGBA")
                        background = Image.new("RGB", rgba.size, "white")
                        background.paste(rgba, mask=rgba.getchannel("A"))
                        normalized.close()
                        rgba.close()
                        normalized = background
                    else:
                        converted = normalized.convert("RGB")
                        normalized.close()
                        normalized = converted
            elif image_format == "PNG":
                if normalized.mode not in ("1", "L", "LA", "P", "RGB", "RGBA", "I", "I;16"):
                    converted = normalized.convert("RGBA")
                    normalized.close()
                    normalized = converted
            elif image_format == "WEBP" and normalized.mode not in ("RGB", "RGBA"):
                converted = normalized.convert("RGBA" if "A" in normalized.getbands() else "RGB")
                normalized.close()
                normalized = converted

            output = BytesIO()
            options = {"format": image_format}
            if image_format == "JPEG":
                options.update(quality=90, optimize=True, progressive=False)
            elif image_format == "PNG":
                options.update(optimize=True)
            elif image_format == "WEBP":
                options.update(quality=90, method=4)
            # Deliberately do not pass EXIF, XMP, ICC, comments, or source info.
            normalized.save(output, **options)
            payload = output.getvalue()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("Image could not be safely normalized.") from exc
        finally:
            if normalized is not None:
                normalized.close()
            self._reset(file)

        if not payload:
            raise ValueError("The processed image is empty.")
        if len(payload) > self.MAX_FILE_SIZE:
            raise ValueError("Processed image exceeds the 10 MB upload limit.")

        # Never retain the original user-controlled filename.
        return ContentFile(payload, name=f"upload{extension}")
