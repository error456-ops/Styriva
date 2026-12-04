"""Streaming upload limits applied before Django writes uploaded bytes to storage."""
from django.core.files.uploadhandler import FileUploadHandler, StopUpload


class STYRIVAUploadLimitHandler(FileUploadHandler):
    """Enforce per-file and aggregate byte limits while multipart data streams in."""

    MAX_FILE_SIZE = 10 * 1024 * 1024
    MAX_TOTAL_SIZE = 40 * 1024 * 1024

    def __init__(self, request=None):
        super().__init__(request)
        self.total_received = 0
        self.current_file_received = 0

    def new_file(self, *args, **kwargs):
        super().new_file(*args, **kwargs)
        self.current_file_received = 0

    def receive_data_chunk(self, raw_data, start):
        chunk_size = len(raw_data)
        self.current_file_received += chunk_size
        self.total_received += chunk_size

        if self.current_file_received > self.MAX_FILE_SIZE:
            self.request._styriva_upload_rejected = True
            self.request._styriva_upload_rejection_reason = (
                "Each image must be 10 MB or smaller."
            )
            raise StopUpload(connection_reset=False)

        if self.total_received > self.MAX_TOTAL_SIZE:
            self.request._styriva_upload_rejected = True
            self.request._styriva_upload_rejection_reason = (
                "Your combined uploads must be 40 MB or less."
            )
            raise StopUpload(connection_reset=False)

        # Pass the chunk to Django's normal memory/temp-file handlers.
        return raw_data

    def file_complete(self, file_size):
        # Let the following Django handler construct the UploadedFile.
        return None
