import time
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from jobs.constants import JobStatus, JobType
from jobs.models import Job
from jobs.services import JobDispatcher

from accounts.services import CreditManager
from selfmirror.models import (
    GeneratedLook,
    EvolvedLook,
    PieceStylingResult,
)


# A job stuck in RUNNING longer than this is treated as crashed.
# Keep it comfortably longer than your slowest AI generation.
STALE_JOB_MINUTES = 30


class Worker:

    # ==========================================================
    # Start Worker
    # ==========================================================

    def start(self):
        print("Worker started...")

        while True:
            # Recover jobs left RUNNING by a crashed or restarted worker.
            self.recover_stale_jobs()

            job = self.get_next_job()

            if job is None:
                # Recover refunds even when there are no new jobs.
                self.retry_pending_refunds()
                time.sleep(5)
                continue

            self.process_job(job)

            # Also retry outstanding refunds after each job.
            self.retry_pending_refunds()

    # ==========================================================
    # Get Next Pending Job
    # ==========================================================

    def get_next_job(self):

        with transaction.atomic():

            job = (
                Job.objects
                .select_for_update(skip_locked=True)
                .filter(job_status=JobStatus.PENDING)
                .order_by("created_at")
                .first()
            )

            if job is None:
                return None

            job.job_status = JobStatus.RUNNING
            job.started_at = timezone.now()
            job.error_message = ""

            job.save(
                update_fields=[
                    "job_status",
                    "started_at",
                    "error_message",
                ]
            )

            print(
                f"Job {job.id} started. "
                f"Type: {job.job_type}"
            )

            return job

    # ==========================================================
    # Mark Style Evolution As Failed (helper)
    # ==========================================================

    def mark_evolution_failed(self, job):
        """Preserve Style Evolution failure handling."""

        if job.job_type != JobType.STYLE_EVOLUTION:
            return

        try:
            consultation = job.consultation

            if consultation is not None:
                consultation.style_evolution_status = "failed"

                consultation.save(
                    update_fields=["style_evolution_status"]
                )

        except Exception as status_error:
            print(
                "Could not update Style Evolution status:"
            )
            print(
                type(status_error).__name__,
                str(status_error),
            )

    # ==========================================================
    # Process Job
    # ==========================================================

    def process_job(self, job):

        try:
            JobDispatcher.execute(job)

            job.job_status = JobStatus.COMPLETED
            job.completed_at = timezone.now()
            job.error_message = ""

            job.save(
                update_fields=[
                    "job_status",
                    "completed_at",
                    "error_message",
                ]
            )

            print(f"Job {job.id} completed successfully.")

        except Exception as error:

            job.job_status = JobStatus.FAILED
            job.completed_at = timezone.now()

            error_text = str(error).lower()

            if "insufficient_quota" in error_text:
                job.error_message = (
                    "Our AI styling service is temporarily unavailable. "
                    "Please try again in a few minutes."
                )

            elif "timeout" in error_text:
                job.error_message = (
                    "Your styling session took longer than expected. "
                    "Please try again."
                )

            elif "connection" in error_text:
                job.error_message = (
                    "Unable to connect to our AI styling service. "
                    "Please try again."
                )

            else:
                job.error_message = (
                    "Something went wrong while generating "
                    "your personalized look. Please try again later."
                )

            # Save FAILED status before attempting a refund.
            job.save(
                update_fields=[
                    "job_status",
                    "completed_at",
                    "error_message",
                ]
            )

            print(f"Job {job.id} failed.")
            print("Error:", type(error).__name__, str(error))

            try:
                self.refund_failed_job(job.id)

            except Exception as refund_error:
                # The failed job remains eligible for another attempt.
                print(f"Credit refund failed for job {job.id}:")
                print(
                    type(refund_error).__name__,
                    str(refund_error),
                )

            self.mark_evolution_failed(job)

    # ==========================================================
    # Recover Jobs Stuck In RUNNING
    # ==========================================================

    def recover_stale_jobs(self):
        """
        If the worker crashes or restarts mid-job, the job stays
        RUNNING forever: the user's credit is already taken, the job
        is never refunded, and the user is blocked from retrying.

        Mark such jobs FAILED so the normal refund logic handles them.
        """

        cutoff = timezone.now() - timedelta(minutes=STALE_JOB_MINUTES)

        stale_job_ids = list(
            Job.objects.filter(
                job_status=JobStatus.RUNNING,
                started_at__lt=cutoff,
            )
            .order_by("started_at")
            .values_list("id", flat=True)[:50]
        )

        for job_id in stale_job_ids:

            try:

                with transaction.atomic():

                    job = (
                        Job.objects
                        .select_for_update()
                        .get(pk=job_id)
                    )

                    if job.job_status != JobStatus.RUNNING:
                        continue

                    job.job_status = JobStatus.FAILED
                    job.completed_at = timezone.now()
                    job.error_message = (
                        "Your styling session took longer than expected. "
                        "Please try again."
                    )

                    job.save(
                        update_fields=[
                            "job_status",
                            "completed_at",
                            "error_message",
                        ]
                    )

                print(f"Stale job {job_id} marked as failed.")

                self.mark_evolution_failed(job)

            except Exception as error:
                print(f"Could not recover stale job {job_id}:")
                print(
                    type(error).__name__,
                    str(error),
                )

    # ==========================================================
    # Refund One Failed Job Safely
    # ==========================================================

    def refund_failed_job(self, job_id):
        """
        Refund one paid credit for a failed job.

        The job row and wallet update are protected by the same
        database transaction. A repeated call cannot refund twice.
        """

        with transaction.atomic():

            locked_job = (
                Job.objects
                .select_for_update()
                .get(pk=job_id)
            )

            if locked_job.job_status != JobStatus.FAILED:
                return False

            payload = locked_job.payload or {}

            # The free signup generation is not a purchased credit,
            # but it is given back if the job fails.
            is_signup_free = (
                locked_job.job_type == JobType.STYLE_GENERATION
                and payload.get("generation_source") == "signup"
            )

            if (
                payload.get("credit_charged") is not True
                and not is_signup_free
            ):
                return False

            if payload.get("credit_refunded", False):
                return False

            if payload.get("credit_refund_skipped"):
                return False

            user = None
            result_exists = False
            skip_reason = None

            # --------------------------------------------------
            # NORMAL STYLE GENERATION
            # --------------------------------------------------

            if locked_job.job_type == JobType.STYLE_GENERATION:

                consultation = locked_job.consultation

                if consultation is None:
                    skip_reason = "missing_consultation"

                else:
                    user = consultation.user

                    result_exists = GeneratedLook.objects.filter(
                        consultation=consultation
                    ).exists()

            # --------------------------------------------------
            # STYLE EVOLUTION
            # --------------------------------------------------

            elif locked_job.job_type == JobType.STYLE_EVOLUTION:

                consultation = locked_job.consultation

                if consultation is None:
                    skip_reason = "missing_consultation"

                else:
                    user = consultation.user

                    # Only a result created for THIS job counts.
                    # An older evolution from an earlier paid job
                    # must not block the refund for a failed new one.
                    result_exists = EvolvedLook.objects.filter(
                        generated_look__consultation=consultation,
                        created_at__gte=locked_job.created_at,
                    ).exists()

            # --------------------------------------------------
            # STYLE MY PIECE
            # --------------------------------------------------

            elif locked_job.job_type == JobType.PIECE_STYLING:

                piece = locked_job.piece_styling

                if piece is None:
                    skip_reason = "missing_piece_styling"

                else:
                    user = piece.user
                    look_number = payload.get("look_number")

                    try:
                        look_number = int(look_number)
                    except (TypeError, ValueError):
                        skip_reason = "missing_or_invalid_look_number"

                    if skip_reason is None:
                        result_exists = PieceStylingResult.objects.filter(
                            piece_styling=piece,
                            order=look_number,
                        ).exists()

            else:
                skip_reason = "unsupported_job_type"

            # --------------------------------------------------
            # DO NOT REFUND IF A RESULT ALREADY EXISTS
            # --------------------------------------------------

            if result_exists:

                payload["credit_refund_skipped"] = "result_exists"
                locked_job.payload = payload
                locked_job.save(update_fields=["payload"])

                print(
                    f"No refund for job {job_id}: "
                    "a generated result already exists."
                )

                return False

            # --------------------------------------------------
            # HANDLE INVALID OR MISSING REFUND INFORMATION
            # --------------------------------------------------

            if user is None and skip_reason is None:
                skip_reason = "account_owner_not_found"

            if skip_reason is not None:

                payload["credit_refund_skipped"] = skip_reason
                locked_job.payload = payload
                locked_job.save(update_fields=["payload"])

                print(
                    f"Refund requires manual review for job "
                    f"{job_id}: {skip_reason}"
                )

                return False

            # --------------------------------------------------
            # REFUND AND MARK AS REFUNDED ATOMICALLY
            # --------------------------------------------------

            if is_signup_free:
                CreditManager.refund_signup_generation(user)
            else:
                CreditManager.add_credits(user, 1)

            payload["credit_refunded"] = True
            locked_job.payload = payload

            locked_job.save(update_fields=["payload"])

            if is_signup_free:
                print(
                    f"Free signup generation restored for job {job_id}."
                )
            else:
                print(f"One credit refunded for job {job_id}.")

            return True

    # ==========================================================
    # Retry Failed Refunds
    # ==========================================================

    def retry_pending_refunds(self):
        """
        Find failed jobs whose paid credits have not been refunded.

        Jobs that are already refunded or deliberately skipped are
        excluded. Without this, the oldest 100 finished jobs would
        fill the batch forever and newer failures would never be
        retried.

        Each refund is independently protected by refund_failed_job().
        If a refund transaction fails, the job remains eligible for
        another attempt on the next worker cycle.
        """

        pending_job_ids = list(
            Job.objects.filter(
                job_status=JobStatus.FAILED,
            )
            .filter(
                Q(payload__credit_charged=True)
                | Q(payload__generation_source="signup")
            )
            .exclude(payload__credit_refunded=True)
            .exclude(payload__has_key="credit_refund_skipped")
            .order_by("created_at")
            .values_list("id", flat=True)[:100]
        )

        for job_id in pending_job_ids:

            try:
                self.refund_failed_job(job_id)

            except Exception as error:
                print(
                    f"Refund retry failed for job {job_id}:"
                )
                print(
                    type(error).__name__,
                    str(error),
                )