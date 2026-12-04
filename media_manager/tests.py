from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import Image

from .manager import MediaManager
from .validator import Validator


def make_image(fmt="JPEG", size=(400, 400), name=None, **save_options):
    stream = BytesIO()
    Image.new("RGB", size, "#cc8844").save(stream, format=fmt, **save_options)
    extension = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}[fmt]
    return SimpleUploadedFile(
        name or f"test{extension}",
        stream.getvalue(),
        content_type="application/octet-stream",
    )


class ImageValidatorTests(SimpleTestCase):
    def setUp(self):
        self.validator = Validator()

    def test_accepts_supported_real_images(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            with self.subTest(fmt=fmt):
                valid, message = self.validator.validate(make_image(fmt))
                self.assertTrue(valid, message)

    def test_rejects_extension_content_mismatch(self):
        valid, _ = self.validator.validate(make_image("PNG", name="fake.jpg"))
        self.assertFalse(valid)

    def test_rejects_non_image_disguised_as_jpg(self):
        upload = SimpleUploadedFile("fake.jpg", b"not an image")
        valid, _ = self.validator.validate(upload)
        self.assertFalse(valid)

    def test_rejects_unsupported_extension(self):
        upload = SimpleUploadedFile("vector.svg", b"<svg></svg>")
        valid, _ = self.validator.validate(upload)
        self.assertFalse(valid)

    def test_rejects_too_small_image(self):
        valid, _ = self.validator.validate(make_image(size=(100, 100)))
        self.assertFalse(valid)

    def test_rejects_dimensions_over_pixel_limit(self):
        upload = make_image(size=(200, 200))
        original_limit = self.validator.MAX_PIXELS
        try:
            self.validator.MAX_PIXELS = 39_999
            valid, _ = self.validator.validate(upload)
            self.assertFalse(valid)
        finally:
            self.validator.MAX_PIXELS = original_limit

    def test_rejects_empty_file(self):
        valid, _ = self.validator.validate(SimpleUploadedFile("empty.jpg", b""))
        self.assertFalse(valid)

    def test_rejects_file_over_ten_mb(self):
        upload = SimpleUploadedFile("large.jpg", b"x" * (10 * 1024 * 1024 + 1))
        valid, message = self.validator.validate(upload)
        self.assertFalse(valid)
        self.assertIn("10 MB", message)

    def test_rejects_animated_webp(self):
        first = Image.new("RGB", (400, 400), "red")
        second = Image.new("RGB", (400, 400), "blue")
        stream = BytesIO()
        first.save(stream, format="WEBP", save_all=True, append_images=[second], duration=100, loop=0)
        upload = SimpleUploadedFile("animated.webp", stream.getvalue())
        valid, message = self.validator.validate(upload)
        self.assertFalse(valid)
        self.assertIn("Animated", message)

    def test_sanitize_reencodes_image_and_preserves_dimensions(self):
        safe = self.validator.sanitize(make_image("PNG"))
        with Image.open(safe) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (400, 400))

    def test_sanitize_strips_exif_metadata(self):
        exif = Image.Exif()
        exif[315] = "STYRIVA test metadata"
        stream = BytesIO()
        Image.new("RGB", (400, 400), "white").save(stream, format="JPEG", exif=exif)
        upload = SimpleUploadedFile("with-metadata.jpg", stream.getvalue())
        safe = self.validator.sanitize(upload)
        with Image.open(safe) as image:
            self.assertEqual(len(image.getexif()), 0)

    def test_sanitize_removes_trailing_embedded_bytes(self):
        original = make_image("JPEG")
        payload = original.read() + b"UNTRUSTED-TRAILING-PAYLOAD"
        upload = SimpleUploadedFile("trailing.jpg", payload)
        safe = self.validator.sanitize(upload)
        self.assertNotIn(b"UNTRUSTED-TRAILING-PAYLOAD", safe.read())


class UploadBatchTests(SimpleTestCase):
    def setUp(self):
        self.manager = MediaManager()

    def test_accepts_valid_batch(self):
        uploads = [make_image("JPEG"), make_image("PNG")]
        valid, message = self.manager.validate_upload_batch(uploads, max_files=16)
        self.assertTrue(valid, message)

    def test_rejects_too_many_files(self):
        uploads = [make_image("JPEG") for _ in range(3)]
        valid, message = self.manager.validate_upload_batch(uploads, max_files=2)
        self.assertFalse(valid)
        self.assertIn("no more than 2", message)

    def test_rejects_aggregate_size_over_limit(self):
        uploads = [make_image("JPEG"), make_image("PNG")]
        valid, message = self.manager.validate_upload_batch(
            uploads,
            max_files=2,
            max_total_size=1,
        )
        self.assertFalse(valid)
        self.assertIn("combined uploads", message)

class StreamingUploadLimitTests(SimpleTestCase):
    def test_stops_single_file_over_limit_before_storage(self):
        from types import SimpleNamespace
        from django.core.files.uploadhandler import StopUpload
        from .upload_handlers import STYRIVAUploadLimitHandler

        request = SimpleNamespace()
        handler = STYRIVAUploadLimitHandler(request)
        handler.MAX_FILE_SIZE = 10
        handler.MAX_TOTAL_SIZE = 100
        handler.new_file("image", "large.jpg", "image/jpeg", 11)
        with self.assertRaises(StopUpload):
            handler.receive_data_chunk(b"x" * 11, 0)
        self.assertTrue(request._styriva_upload_rejected)

    def test_stops_aggregate_upload_over_limit(self):
        from types import SimpleNamespace
        from django.core.files.uploadhandler import StopUpload
        from .upload_handlers import STYRIVAUploadLimitHandler

        request = SimpleNamespace()
        handler = STYRIVAUploadLimitHandler(request)
        handler.MAX_FILE_SIZE = 10
        handler.MAX_TOTAL_SIZE = 10
        handler.new_file("first", "first.jpg", "image/jpeg", 6)
        handler.receive_data_chunk(b"x" * 6, 0)
        handler.new_file("second", "second.jpg", "image/jpeg", 5)
        with self.assertRaises(StopUpload):
            handler.receive_data_chunk(b"y" * 5, 0)
        self.assertTrue(request._styriva_upload_rejected)
