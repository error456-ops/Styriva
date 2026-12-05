import logging
import os

from django.conf import settings
from django.core.files.base import File, ContentFile
from django.db import transaction

from jobs.constants import JobStatus, JobType
from jobs.models import Job

from selfmirror.ai import StyleEngine
from selfmirror.StyleEvolution import StyleEvolution

from selfmirror.models import (
    GeneratedLook,
    EvolvedLook,
    PieceStyling,
    PieceStylingResult,
)

from selfmirror.piece_styling_engine import PieceStylingEngine

logger = logging.getLogger(__name__)


# ==============================================================
# Cloudinary-compatible file helper
# ==============================================================

def to_django_file(value, default_name="image.png"):

    if isinstance(value, (bytes, bytearray)):

        return ContentFile(
            bytes(value),
            name=default_name
        )

    if isinstance(value, File):

        return value

    if isinstance(value, str):

        candidates = (
            value,
            os.path.join(settings.MEDIA_ROOT, value),
        )

        for candidate in candidates:

            if os.path.isfile(candidate):

                with open(candidate, "rb") as f:

                    return ContentFile(
                        f.read(),
                        name=os.path.basename(candidate)
                    )

    return value


def _require_running_job(job_id):
    """Lock a job and reject result persistence after it becomes terminal.

    Stale-job recovery uses the same row lock, preventing a late AI result
    from being saved after the job has been failed and refunded. Call only
    inside transaction.atomic().
    """
    locked_job = Job.objects.select_for_update().get(pk=job_id)
    if locked_job.job_status != JobStatus.RUNNING:
        raise RuntimeError(
            "This generation job is no longer active. "
            "The late result was discarded."
        )
    return locked_job


class JobDispatcher:

    # ==========================================================
    # Job Router
    # ==========================================================

    @staticmethod
    def execute(job):

        if job.job_type == JobType.STYLE_GENERATION:

            return JobDispatcher.handle_style_generation(job)

        elif job.job_type == JobType.STYLE_EVOLUTION:

            return JobDispatcher.handle_style_evolution(job)

        elif job.job_type == JobType.IMAGE_PROCESSING:

            return JobDispatcher.handle_image_processing(job)

        elif job.job_type == JobType.PIECE_STYLING:

            return JobDispatcher.handle_piece_styling(job)

        else:

            raise ValueError(
                f"Unknown job type: {job.job_type}"
            )

    # ==========================================================
    # Style Generation - EXISTING PIPELINE
    # ==========================================================

    @staticmethod
    def handle_style_generation(job):

        consultation = job.consultation

        if consultation is None:

            raise ValueError(
                "Style generation job does not "
                "have a consultation."
            )

        # If this job is run twice, do not generate (and pay AI
        # costs for) a second look for the same consultation.
        existing_look = (
            GeneratedLook.objects
            .filter(consultation=consultation)
            .order_by("-created_at")
            .first()
        )

        if existing_look is not None:

            logger.info(
                "Style generation skipped for consultation %s: "
                "a look already exists.",
                consultation.id,
            )

            return existing_look

        engine = StyleEngine(consultation.id)

        result = engine.run()

        if not result:

            raise RuntimeError(
                "StyleEngine returned no result."
            )

        styling_result = result.get("styling_result")
        generated_image = result.get("generated_image")

        if not styling_result:

            raise RuntimeError(
                "StyleEngine returned no styling result."
            )

        if not generated_image:

            raise RuntimeError(
                "Style generation completed without "
                "a generated image."
            )

        # Persist only while this job still owns the RUNNING state.
        # Stale-job recovery takes the same lock before failing/refunding.
        with transaction.atomic():
            _require_running_job(job.pk)

            existing_look = (
                GeneratedLook.objects
                .filter(consultation=consultation)
                .order_by("-created_at")
                .first()
            )
            if existing_look is not None:
                return existing_look

            generated_look = GeneratedLook.objects.create(
                consultation=consultation,
                selected_top=styling_result.get("selected_top"),
                selected_bottom=styling_result.get("selected_bottom"),
                selected_dress=styling_result.get("selected_dress"),
                selected_shoe=styling_result.get("selected_shoe"),
                selected_scarf=styling_result.get("selected_scarf"),
                title=styling_result.get("title", "Generated Look"),
                score=styling_result.get("confidence", 0),
                styling_rationale=styling_result.get("styling_rationale"),
                makeup_recommendation=styling_result.get("makeup_recommendation"),
                hair_recommendation=styling_result.get("hair_recommendation"),
                accessory_recommendation=styling_result.get("accessory_recommendation"),
                render_prompt=styling_result.get("render_prompt"),
                generated_image=to_django_file(generated_image, "look.png"),
            )

        logger.info(
            "Style generation completed. Generated look ID: %s",
            generated_look.id,
        )

        return generated_look

    # ==========================================================
    # Style Evolution - EXISTING PIPELINE
    # ==========================================================

    @staticmethod
    def handle_style_evolution(job):

        consultation = job.consultation

        generated_look = (
            GeneratedLook.objects
            .filter(consultation=consultation)
            .latest("created_at")
        )

        payload = job.payload or {}

        style_preference = payload.get(
            "style_preference",
            ""
        )

        extras = payload.get("extras", [])

        engine = StyleEvolution(

            consultation=consultation,

            generated_image=generated_look.generated_image,

            styling_result=generated_look,

            extras=extras,

            style_preference=style_preference,
        )

        result = engine.evolve()

        if not result or not result.get("generated_image"):

            raise RuntimeError(
                "Style evolution did not return a generated image."
            )

        with transaction.atomic():
            _require_running_job(job.pk)

            evolved = EvolvedLook(
                generated_look=generated_look,
                style_preference=result.get("style_preference", style_preference),
                selected_extras=extras,
                added_items=result.get("added_items", []),
                reasoning=result.get("reasoning", ""),
                makeup_recommendation=result.get("makeup", ""),
                hair_recommendation=result.get("hair", ""),
                accessory_recommendation=result.get("accessories", ""),
                render_prompt=result.get("render_prompt", ""),
            )
            evolved.evolved_image = to_django_file(
                result.get("generated_image"), "evolved.png"
            )
            evolved.save()

        logger.info(
            "Style evolution completed. Evolved look ID: %s",
            evolved.id,
        )

        return evolved

    # ==========================================================
    # Image Processing - EXISTING
    # ==========================================================

    @staticmethod
    def handle_image_processing(job):

        raise NotImplementedError(
            "Image Processing worker "
            "is not implemented yet."
        )

    # ==========================================================
    # STYLE MY PIECE - ONE LOOK PER JOB
    # ==========================================================

    @staticmethod
    def handle_piece_styling(job):

        piece = job.piece_styling

        if piece is None:

            raise ValueError(
                "Piece Styling job has no PieceStyling record."
            )

        payload = job.payload or {}

        try:

            # Refresh from database in case an earlier job
            # has already advanced the next look number.
            piece.refresh_from_db()

            next_number = piece.next_look_number

            # The look number the user was charged for (or got free).
            # Older jobs without a stored number fall back to the
            # next expected look.
            paid_number = payload.get("look_number") or next_number

            if paid_number > PieceStylingEngine.NUMBER_OF_LOOKS:

                # Raising (instead of returning "done") lets the
                # worker refund the credit for an impossible look.
                raise RuntimeError(
                    f"Look {paid_number} is beyond the "
                    f"{PieceStylingEngine.NUMBER_OF_LOOKS} allowed looks."
                )

            # Duplicate run: this look was already generated.
            # Do nothing, so a re-run never creates a free extra look.
            already_done = (
                paid_number < next_number
                or PieceStylingResult.objects.filter(
                    piece_styling=piece,
                    order=paid_number,
                ).exists()
            )

            if already_done:

                logger.info(
                    "Piece styling look %s for piece %s skipped: "
                    "already generated.",
                    paid_number,
                    piece.id,
                )

                return {
                    "piece_styling_id": piece.id,
                    "status": "completed",
                    "look_number": paid_number,
                    "message": "This look was already generated.",
                }

            if paid_number > next_number:

                raise RuntimeError(
                    f"Look {paid_number} requested out of order. "
                    f"Expected look {next_number}."
                )

            look_number = paid_number

            piece.status = "processing"
            piece.save(update_fields=["status"])

            # Generate exactly one look.
            engine = PieceStylingEngine(piece.id)
            result = engine.run()

            if not result or not result.get("generated_image"):

                raise RuntimeError(
                    "Piece Styling did not return a generated image."
                )

            if not result.get("title") or not result.get("description"):

                raise RuntimeError(
                    "Piece Styling result is missing its title or description."
                )

            returned_look_number = result.get("look_number")

            if returned_look_number != look_number:

                raise RuntimeError(
                    "The generated look number does not match "
                    "the next expected look number."
                )

            # Save the result and advance the counter together.
            # If the database save fails, the counter is not advanced.
            with transaction.atomic():
                # Match request-side lock order: piece, then job. Stale
                # recovery locks only the job row and never waits on piece.
                locked_piece = (
                    PieceStyling.objects
                    .select_for_update()
                    .get(pk=piece.pk)
                )
                _require_running_job(job.pk)

                # Never create a duplicate result if another execution
                # completed this look while this worker waited for the lock.
                if PieceStylingResult.objects.filter(
                    piece_styling=locked_piece, order=look_number
                ).exists():
                    return {
                        "piece_styling_id": locked_piece.id,
                        "status": "completed",
                        "look_number": look_number,
                        "message": "This look was already generated.",
                    }

                if locked_piece.next_look_number != look_number:
                    raise RuntimeError(
                        "Another Style My Piece job changed the "
                        "next look number. This result was not saved."
                    )

                PieceStylingResult.objects.create(
                    piece_styling=locked_piece,
                    title=result["title"],
                    description=result["description"],
                    render_prompt=result.get("render_prompt", ""),
                    generated_image=to_django_file(
                        result["generated_image"],
                        f"piece_look_{look_number}.png"
                    ),
                    order=look_number,
                )

                locked_piece.next_look_number = look_number + 1
                locked_piece.status = "completed"
                locked_piece.save(
                    update_fields=["next_look_number", "status"]
                )

            logger.info(
                "Style My Piece look %s completed for piece %s "
                "(%s/%s looks generated).",
                look_number,
                piece.id,
                piece.results.count(),
                PieceStylingEngine.NUMBER_OF_LOOKS,
            )

            return {
                "piece_styling_id": piece.id,
                "status": "completed",
                "look_number": look_number,
                "title": result["title"],
                "description": result["description"],
                "remaining_looks": max(
                    0,
                    PieceStylingEngine.NUMBER_OF_LOOKS
                    - look_number
                ),
            }

        except Exception:
            # Do not overwrite the state of a job already failed by recovery.
            try:
                with transaction.atomic():
                    locked_piece = (
                        PieceStyling.objects
                        .select_for_update()
                        .get(pk=piece.pk)
                    )
                    locked_job = Job.objects.select_for_update().get(pk=job.pk)
                    if locked_job.job_status == JobStatus.RUNNING:
                        locked_piece.status = "failed"
                        locked_piece.save(update_fields=["status"])
            except Exception:
                logger.exception(
                    "Could not update PieceStyling failure status for job %s",
                    job.pk,
                )
            raise