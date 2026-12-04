
from django.db import transaction

from jobs.models import Job
from jobs.constants import JobType, JobStatus
from selfmirror.models import StyleConsultation, PieceStyling


class JobQueue:

    # ==========================================================
    # Payload Helper
    # ==========================================================

    @staticmethod
    def prepare_payload(payload=None, **defaults):
        """
        Ensure every job has consistent credit-tracking fields.
        Preserve any explicitly supplied payload values.
        """

        job_payload = dict(payload or {})

        for key, value in defaults.items():
            job_payload.setdefault(key, value)

        return job_payload

    # ==========================================================
    # STYLE GENERATION
    # ==========================================================

    @staticmethod
    @transaction.atomic
    def create_style_generation_job(
        consultation: StyleConsultation,
        payload=None,
    ):

        locked_consultation = (
            StyleConsultation.objects
            .select_for_update()
            .get(pk=consultation.pk)
        )

        existing_job = Job.objects.filter(
            consultation=locked_consultation,
            job_type=JobType.STYLE_GENERATION,
            job_status__in=[
                JobStatus.PENDING,
                JobStatus.RUNNING,
            ],
        ).order_by("created_at").first()

        if existing_job:
            return existing_job, False

        job_payload = JobQueue.prepare_payload(
            payload,
            credit_charged=False,
            credit_refunded=False,
            credit_type="generation",
        )

        job = Job.objects.create(
            consultation=locked_consultation,
            job_type=JobType.STYLE_GENERATION,
            payload=job_payload,
        )

        return job, True

    # ==========================================================
    # STYLE EVOLUTION
    # ==========================================================

    @staticmethod
    @transaction.atomic
    def create_style_evolution_job(
        consultation: StyleConsultation,
        style_preference: str,
        extras: list,
    ):

        locked_consultation = (
            StyleConsultation.objects
            .select_for_update()
            .get(pk=consultation.pk)
        )

        existing_job = Job.objects.filter(
            consultation=locked_consultation,
            job_type=JobType.STYLE_EVOLUTION,
            job_status__in=[
                JobStatus.PENDING,
                JobStatus.RUNNING,
            ],
        ).order_by("created_at").first()

        if existing_job:
            return existing_job, False

        job_payload = {
            "style_preference": style_preference,
            "extras": extras,
            "credit_charged": False,
            "credit_refunded": False,
            "credit_type": "style_evolution",
        }

        job = Job.objects.create(
            consultation=locked_consultation,
            job_type=JobType.STYLE_EVOLUTION,
            payload=job_payload,
        )

        return job, True

    # ==========================================================
    # IMAGE PROCESSING
    # ==========================================================

    @staticmethod
    @transaction.atomic
    def create_image_processing_job(
        consultation: StyleConsultation,
        payload=None,
    ):

        locked_consultation = (
            StyleConsultation.objects
            .select_for_update()
            .get(pk=consultation.pk)
        )

        existing_job = Job.objects.filter(
            consultation=locked_consultation,
            job_type=JobType.IMAGE_PROCESSING,
            job_status__in=[
                JobStatus.PENDING,
                JobStatus.RUNNING,
            ],
        ).order_by("created_at").first()

        if existing_job:
            return existing_job

        job_payload = JobQueue.prepare_payload(
            payload,
            credit_charged=False,
            credit_refunded=False,
        )

        return Job.objects.create(
            consultation=locked_consultation,
            job_type=JobType.IMAGE_PROCESSING,
            payload=job_payload,
        )

    # ==========================================================
    # STYLE MY PIECE - ONE LOOK PER JOB
    # ==========================================================

    @staticmethod
    @transaction.atomic
    def create_piece_styling_job(
        piece_styling: PieceStyling,
        payload=None,
    ):

        locked_piece = (
            PieceStyling.objects
            .select_for_update()
            .get(pk=piece_styling.pk)
        )

        existing_job = Job.objects.filter(
            piece_styling=locked_piece,
            job_type=JobType.PIECE_STYLING,
            job_status__in=[
                JobStatus.PENDING,
                JobStatus.RUNNING,
            ],
        ).order_by("created_at").first()

        if existing_job:
            return existing_job

        job_payload = JobQueue.prepare_payload(
            payload,
            credit_charged=False,
            credit_refunded=False,
            credit_type="piece_styling",
        )

        return Job.objects.create(
            piece_styling=locked_piece,
            job_type=JobType.PIECE_STYLING,
            payload=job_payload,
        )
