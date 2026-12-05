from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from jobs.constants import JobStatus, JobType
from jobs.models import Job
from django.contrib.auth import get_user_model
from accounts.models import Profile
from selfmirror.models import StyleConsultation
from jobs.worker import Worker
from jobs.services import _require_running_job
from django.db import transaction


class WorkerStateSafetyTests(TestCase):
    def make_running_job(self, **overrides):
        values = {
            "job_type": JobType.STYLE_GENERATION,
            "job_status": JobStatus.RUNNING,
            "started_at": timezone.now(),
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def test_heartbeat_refreshes_only_running_jobs(self):
        stale_time = timezone.now() - timedelta(minutes=40)
        running_job = self.make_running_job(started_at=stale_time)
        failed_job = self.make_running_job(
            job_status=JobStatus.FAILED, started_at=stale_time
        )

        self.assertTrue(Worker.heartbeat_job(running_job.pk))
        self.assertFalse(Worker.heartbeat_job(failed_job.pk))

        running_job.refresh_from_db()
        failed_job.refresh_from_db()
        self.assertGreater(running_job.started_at, stale_time)
        self.assertEqual(failed_job.started_at, stale_time)

    def test_failed_job_cannot_persist_a_late_result(self):
        job = self.make_running_job(job_status=JobStatus.FAILED)
        with transaction.atomic():
            with self.assertRaisesMessage(
                RuntimeError, "This generation job is no longer active."
            ):
                _require_running_job(job.pk)

    @patch("jobs.worker.JobDispatcher.execute")
    def test_worker_does_not_overwrite_state_changed_during_execution(
        self, execute
    ):
        job = self.make_running_job()

        def mark_failed(_job):
            Job.objects.filter(pk=job.pk).update(
                job_status=JobStatus.FAILED
            )

        execute.side_effect = mark_failed

        Worker().process_job(job)

        job.refresh_from_db()
        self.assertEqual(job.job_status, JobStatus.FAILED)

    @patch.object(Worker, "_job_has_persisted_result", return_value=True)
    def test_stale_job_with_saved_result_is_recovered_as_completed(
        self, has_result
    ):
        job = self.make_running_job(
            started_at=timezone.now() - timedelta(minutes=45)
        )

        Worker().recover_stale_jobs()

        job.refresh_from_db()
        self.assertEqual(job.job_status, JobStatus.COMPLETED)
        has_result.assert_called_once()

    @patch.object(Worker, "_job_has_persisted_result", return_value=False)
    def test_stale_job_without_result_is_failed_for_refund_flow(
        self, has_result
    ):
        job = self.make_running_job(
            started_at=timezone.now() - timedelta(minutes=45)
        )

        Worker().recover_stale_jobs()

        job.refresh_from_db()
        self.assertEqual(job.job_status, JobStatus.FAILED)
        self.assertTrue(job.error_message)
        has_result.assert_called_once()
    def test_failed_paid_job_refunds_only_once(self):
        user = get_user_model().objects.create_user(
            username="worker-refund-user",
            email="worker-refund@example.com",
            password="StrongPassword123!",
        )
        consultation = StyleConsultation.objects.create(
            user=user,
            gender="women",
            occasion="casual",
            vibe="relaxed",
            weather="mild",
            user_model_photo="test-user-photo.png",
        )
        job = Job.objects.create(
            job_type=JobType.STYLE_GENERATION,
            job_status=JobStatus.FAILED,
            consultation=consultation,
            payload={
                "credit_charged": True,
                "credit_refunded": False,
                "generation_source": "credit",
            },
        )

        worker = Worker()
        self.assertTrue(worker.refund_failed_job(job.pk))
        self.assertFalse(worker.refund_failed_job(job.pk))

        self.assertEqual(Profile.objects.get(user=user).credits, 1)
        job.refresh_from_db()
        self.assertTrue(job.payload["credit_refunded"])

