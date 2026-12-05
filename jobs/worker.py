import time
from threading import Event, Thread
from datetime import timedelta

from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from jobs.constants import JobStatus, JobType
from jobs.models import Job
from jobs.services import JobDispatcher

from accounts.models import Profile
from accounts.services import CreditManager
from selfmirror.models import (
    GeneratedLook,
    EvolvedLook,
    PieceStylingResult,
)


# A job stuck in RUNNING longer than this is treated as crashed.
# Keep it comfortably longer than your slowest AI generation.
STALE_JOB_MINUTES = 30
HEARTBEAT_INTERVAL_SECONDS = 60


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
                # An older failed job must not overwrite the status of a
                # newer evolution job that is already queued or running.
                newer_active_job = Job.objects.filter(
                    consultation_id=consultation.pk,
                    job_type=JobType.STYLE_EVOLUTION,
                    job_status__in=[JobStatus.PENDING, JobStatus.RUNNING],
                ).exclude(pk=job.pk).exists()

                if newer_active_job:
                    return

                consultation.style_evolution_status = "failed"
                consultation.save(update_fields=["style_evolution_status"])

        except Exception as status_error:
            print(
                "Could not update Style Evolution status:"
            )
            print(
                type(status_error).__name__,
                str(status_error),
            )

    # ==========================================================
    # Job Heartbeat
    # ==========================================================

    @staticmethod
    def heartbeat_job(job_id):
        """Refresh the running-job lease without changing its status."""
        return Job.objects.filter(
            pk=job_id,
            job_status=JobStatus.RUNNING,
        ).update(started_at=timezone.now()) == 1

    def _heartbeat_loop(self, job_id, stop_event):
        """Keep long AI calls alive; a crashed process stops heartbeating."""
        while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
            close_old_connections()
            try:
                if not self.heartbeat_job(job_id):
                    return
            except Exception as error:
                print(
                    f"Could not refresh heartbeat for job {job_id}: "
                    f"{type(error).__name__}: {error}"
                )
            finally:
                close_old_connections()

    # ==========================================================
    # Process Job
    # ==========================================================

    def process_job(self, job):
        heartbeat_stop = Event()
        heartbeat_thread = Thread(
            target=self._heartbeat_loop,
            args=(job.pk, heartbeat_stop),
            name=f"styriva-job-heartbeat-{job.pk}",
            daemon=True,
        )
        heartbeat_thread.start()

        try:
            try:
                JobDispatcher.execute(job)
            finally:
                heartbeat_stop.set()
                heartbeat_thread.join(timeout=5)

            # A recovery process may have changed the state while the AI
            # request was running. Never overwrite a terminal state.
            with transaction.atomic():
                locked_job = (
                    Job.objects.select_for_update().get(pk=job.pk)
                )
                if locked_job.job_status != JobStatus.RUNNING:
                    print(
                        f"Job {job.id} finished after its state changed to "
                        f"{locked_job.job_status}; preserving that state."
                    )
                    return

                locked_job.job_status = JobStatus.COMPLETED
                locked_job.completed_at = timezone.now()
                locked_job.error_message = ""
                locked_job.save(
                    update_fields=[
                        "job_status",
                        "completed_at",
                        "error_message",
                    ]
                )

            print(f"Job {job.id} completed successfully.")

        except Exception as error:
            error_text = str(error).lower()

            if "insufficient_quota" in error_text:
                message = (
                    "Our AI styling service is temporarily unavailable. "
                    "Please try again in a few minutes."
                )
            elif "timeout" in error_text:
                message = (
                    "Your styling session took longer than expected. "
                    "Please try again."
                )
            elif "connection" in error_text:
                message = (
                    "Unable to connect to our AI styling service. "
                    "Please try again."
                )
            else:
                message = (
                    "Something went wrong while generating "
                    "your personalized look. Please try again later."
                )

            transitioned_to_failed = False
            with transaction.atomic():
                locked_job = (
                    Job.objects.select_for_update().get(pk=job.pk)
                )
                if locked_job.job_status == JobStatus.RUNNING:
                    locked_job.job_status = JobStatus.FAILED
                    locked_job.completed_at = timezone.now()
                    locked_job.error_message = message
                    locked_job.save(
                        update_fields=[
                            "job_status",
                            "completed_at",
                            "error_message",
                        ]
                    )
                    transitioned_to_failed = True

            if not transitioned_to_failed:
                print(
                    f"Job {job.id} raised an error after its state changed; "
                    "preserving the existing state."
                )
                print("Error:", type(error).__name__, str(error))
                return

            print(f"Job {job.id} failed.")
            print("Error:", type(error).__name__, str(error))

            try:
                self.refund_failed_job(job.id)
            except Exception as refund_error:
                # The failed job remains eligible for another refund attempt.
                print(f"Credit refund failed for job {job.id}:")
                print(
                    type(refund_error).__name__,
                    str(refund_error),
                )

            self.mark_evolution_failed(job)

    # ==========================================================
    # Recover Jobs Stuck In RUNNING
    # ==========================================================

    def _job_has_persisted_result(self, job):
        """Return whether this job already has its expected saved result."""
        if job.job_type == JobType.STYLE_GENERATION:
            return bool(
                job.consultation_id
                and GeneratedLook.objects.filter(
                    consultation_id=job.consultation_id
                ).exists()
            )

        if job.job_type == JobType.STYLE_EVOLUTION:
            if not job.consultation_id:
                return False

            # Bound this job's result window so a later retry's result does
            # not accidentally suppress the refund for an older failed job.
            next_job = (
                Job.objects
                .filter(
                    consultation_id=job.consultation_id,
                    job_type=JobType.STYLE_EVOLUTION,
                    created_at__gt=job.created_at,
                )
                .order_by("created_at", "pk")
                .first()
            )
            results = EvolvedLook.objects.filter(
                generated_look__consultation_id=job.consultation_id,
                created_at__gte=job.created_at,
            )
            if next_job is not None:
                results = results.filter(created_at__lt=next_job.created_at)
            return results.exists()

        if job.job_type == JobType.PIECE_STYLING:
            if not job.piece_styling_id:
                return False
            try:
                look_number = int((job.payload or {}).get("look_number"))
            except (TypeError, ValueError):
                return False
            return PieceStylingResult.objects.filter(
                piece_styling_id=job.piece_styling_id,
                order=look_number,
            ).exists()

        return False

    def recover_stale_jobs(self):
        """
        A live worker refreshes started_at as a heartbeat. If the worker
        crashes, the heartbeat stops and the job becomes stale. A saved
        result is preserved as COMPLETED; otherwise the job is FAILED and
        the normal refund flow can restore the user's credit.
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

                    # The candidate list may have been read just before a
                    # heartbeat refreshed this job. Re-check under the lock.
                    if job.started_at is None or job.started_at >= cutoff:
                        continue

                    if self._job_has_persisted_result(job):
                        # The result committed just before this recovery
                        # acquired the row lock. Preserve it as completed.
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
                        recovered_status = JobStatus.COMPLETED
                    else:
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
                        recovered_status = JobStatus.FAILED

                print(
                    f"Stale job {job_id} recovered as {recovered_status}."
                )

                if recovered_status == JobStatus.FAILED:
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
            # Use the same wallet-first lock order as generation requests.
            # This avoids a wallet/job deadlock during simultaneous retries.
            candidate_job = (
                Job.objects
                .select_related("consultation", "piece_styling")
                .get(pk=job_id)
            )
            candidate_user_id = None
            if candidate_job.consultation_id:
                candidate_user_id = candidate_job.consultation.user_id
            elif candidate_job.piece_styling_id:
                candidate_user_id = candidate_job.piece_styling.user_id

            if candidate_user_id is not None:
                Profile.objects.select_for_update().filter(
                    user_id=candidate_user_id
                ).first()

            locked_job = (
                Job.objects
                .select_for_update()
                .select_related("consultation", "piece_styling")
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

                    # Only a result in this job's time window counts.
                    # A later retry must not suppress this job's refund.
                    result_exists = self._job_has_persisted_result(locked_job)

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