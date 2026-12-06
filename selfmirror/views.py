import hashlib
import json
import logging
import re
import time
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

import razorpay

from django.conf import settings
from django.core.cache import cache
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.models import Payment, Profile
from accounts.services import CreditManager
from jobs.constants import JobStatus, JobType
from jobs.models import Job
from jobs.queue import JobQueue
from media_manager.manager import MediaManager
from selfmirror.models import PieceStylingResult

from .abuse_protection import is_rate_limited
from .models import (
    EvolvedLook,
    GeneratedLook,
    PieceStyling,
    StyleConsultation,
)

logger = logging.getLogger(__name__)


def manifest(request):
    return render(
        request,
        "manifest.webmanifest",
        content_type="application/manifest+json"
    )


def service_worker(request):
    file_path = Path(settings.BASE_DIR) / "static" / "service-worker.js"

    response = FileResponse(
        open(file_path, "rb"),
        content_type="application/javascript"
    )

    response["Service-Worker-Allowed"] = "/"
    response["Cache-Control"] = "no-cache"

    return response


def offline_view(request):
    return render(request, "offline.html")


# ==========================================================
# Constants
# ==========================================================

RAZORPAY_PLANS = {
    "mini":       {"name": "Mini",        "amount": 4900,  "credits": 1},
    "starter":    {"name": "Starter",     "amount": 9900,  "credits": 2},
    "stylelover": {"name": "Style Lover", "amount": 19900, "credits": 5},
    "fashionpro": {"name": "Fashion Pro", "amount": 39900, "credits": 10},
}

# Style My Piece: guests get one trial upload per session with a single
# look. For accounts, the first FREE_PIECE_LOOKS looks (counted across
# all garments) are free; every further look costs one credit.
FREE_PIECE_LOOKS = 6

# Maximum looks generated per uploaded garment. Must match
# PieceStylingEngine.NUMBER_OF_LOOKS.
MAX_PIECE_LOOKS = 6


def piece_generation_requires_credit(completed_or_reserved_looks):
    """Return whether Style My Piece has exhausted its separate free allowance."""
    return completed_or_reserved_looks >= FREE_PIECE_LOOKS

# Free-text styling options (occasion, vibe, weather, ...) can end up
# inside AI prompts, so they are tightly restricted.
MAX_OPTION_LENGTH = 40
MAX_EXTRAS = 10
SAFE_OPTION_PATTERN = re.compile(r"^[\w\s&/\-',.()+]+$")


def clean_option(raw_value, model=None, field_name=None):
    """
    Validate one styling option that may be placed into an AI prompt.

    - If the model field defines `choices`, only those values (or their
      display labels) are accepted.
    - Otherwise the value must be short and contain only letters,
      numbers, spaces and basic punctuation.

    Returns (is_valid, cleaned_value). A missing or empty value is
    returned unchanged so the existing defaults keep working.
    """

    if raw_value is None:
        return True, None

    value = " ".join(str(raw_value).split())

    if not value:
        return True, ""

    allowed = None

    if model is not None and field_name:
        try:
            field = model._meta.get_field(field_name)

            allowed = set()

            for choice_value, choice_label in field.flatchoices:
                if choice_value in ("", None):
                    continue

                allowed.add(str(choice_value))
                allowed.add(str(choice_label))

        except Exception:
            allowed = None

    if allowed:
        return value in allowed, value

    if len(value) > MAX_OPTION_LENGTH:
        return False, value

    if not SAFE_OPTION_PATTERN.match(value):
        return False, value

    return True, value


# ==========================================================
# Helpers
# ==========================================================

def rate_limited_response():
    return JsonResponse(
        {
            "success": False,
            "rate_limited": True,
            "message": "Too many requests. Please wait a moment and try again.",
        },
        status=429,
    )


def signup_url_with_next(next_url):
    """Build /signup/?next=<where the user should return after signup>."""
    return reverse("signup") + "?" + urlencode({"next": next_url})


def can_access_consultation(request, consultation):
    """
    A consultation may only be viewed or modified by its owner.
    Account consultations belong to that user; guest consultations
    belong to the browser session that created them.
    """
    if consultation.user_id is not None:
        return (
            request.user.is_authenticated
            and consultation.user_id == request.user.id
        )

    return consultation.id in request.session.get("consultation_ids", [])


def get_consultation_for_request(request, consultation_id):
    """Return an owned consultation; log safe diagnostics for 404 investigations."""
    consultation = StyleConsultation.objects.filter(
        id=consultation_id
    ).first()

    if consultation is None:
        logger.warning(
            "Consultation result unavailable: consultation %s does not exist.",
            consultation_id,
        )
        raise Http404("Consultation not found.")

    if not can_access_consultation(request, consultation):
        logger.warning(
            "Consultation result access denied: consultation %s is not owned by this session.",
            consultation_id,
        )
        raise Http404("Consultation not found.")

    return consultation


def razorpay_client():
    return razorpay.Client(
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
    )


# ==========================================================
# Splash / Feature chooser
# ==========================================================

def splash(request):
    return render(request, "splash.html")


def choose_feature(request):
    return render(request, "choose_feature.html")


# ==========================================================
# Generate Style Look
# ==========================================================


def generate_style_look(request):

    if request.method != "POST":
        return render(request, "generate_style_look.html")

    # ------------------------------------------------------
    # STEP 1: Abuse protection
    # ------------------------------------------------------
    if is_rate_limited(request):
        logger.warning(
            "Generation request rejected by abuse protection (path=%s, authenticated=%s).",
            request.path,
            bool(request.user.is_authenticated),
        )
        return rate_limited_response()

    # ------------------------------------------------------
    # STEP 2: Guest session check
    # ------------------------------------------------------
    if not request.user.is_authenticated:

        if request.session.get("free_generation_used", False):
            logger.info("Guest generation blocked: complimentary generation already used.")
            return JsonResponse(
                {
                    "success": False,
                    "requires_signup": True,
                    "redirect_url": signup_url_with_next(
                        reverse("generate_style_look")
                    ),
                    "message": (
                        "Your complimentary styling session "
                        "has been completed."
                    ),
                },
                status=403,
            )

    # ------------------------------------------------------
    # STEP 3: Early authenticated-user credit check
    # Final credit check happens inside the transaction.
    # ------------------------------------------------------
    else:

        if not CreditManager.can_generate(request.user):
            logger.info(
                "Authenticated generation blocked by credit check (user_id=%s).",
                request.user.pk,
            )
            return JsonResponse(
                {
                    "success": False,
                    "requires_upgrade": True,
                    "message": (
                        "You've used your free styling session "
                        "and have no credits remaining."
                    ),
                },
                status=403,
            )

    # ------------------------------------------------------
    # STEP 4: Collect uploaded images
    # ------------------------------------------------------
    user_model_photo = request.FILES.get("user_model_photo")
    if getattr(request, "_styriva_upload_rejected", False):
        return JsonResponse(
            {
                "success": False,
                "message": getattr(
                    request,
                    "_styriva_upload_rejection_reason",
                    "The uploaded files exceed the allowed limits.",
                ),
            },
            status=400,
        )

    optional_files = {}

    for prefix in ("top", "bottom", "dress", "shoe", "scarf"):
        for i in range(1, 4):
            field = f"{prefix}_{i}"
            optional_files[field] = request.FILES.get(field)

    uploaded_files = {
        "user_model_photo": user_model_photo,
        **optional_files,
    }

    # Reject unexpected or repeated multipart fields instead of silently
    # accepting only the last file for a duplicated field name.
    allowed_upload_fields = set(uploaded_files)
    unexpected_fields = set(request.FILES.keys()) - allowed_upload_fields
    if unexpected_fields:
        return JsonResponse(
            {"success": False, "message": "The upload contains an unexpected file field."},
            status=400,
        )

    all_uploaded_files = []
    for field_name in request.FILES.keys():
        field_files = request.FILES.getlist(field_name)
        if len(field_files) != 1:
            return JsonResponse(
                {"success": False, "message": "Please upload only one image per field."},
                status=400,
            )
        all_uploaded_files.extend(field_files)

    media_manager = MediaManager()
    batch_valid, batch_message = media_manager.validate_upload_batch(
        all_uploaded_files,
        max_files=16,
        max_total_size=40 * 1024 * 1024,
    )
    if not batch_valid:
        return JsonResponse(
            {"success": False, "message": batch_message},
            status=400,
        )

    # ------------------------------------------------------
    # STEP 5: Validate required images
    # ------------------------------------------------------
    if user_model_photo is None:
        return JsonResponse(
            {
                "success": False,
                "message": "Please upload your photo.",
            },
            status=400,
        )

    garment_fields = [
        f"{prefix}_{i}"
        for prefix in ("top", "bottom", "dress")
        for i in range(1, 4)
    ]

    if not any(
        optional_files[field] is not None
        for field in garment_fields
    ):
        return JsonResponse(
            {
                "success": False,
                "message": (
                    "Please upload at least one top, bottom "
                    "or one-piece."
                ),
            },
            status=400,
        )

    # ------------------------------------------------------
    # STEP 6: Validate uploaded files
    # ------------------------------------------------------
    for field_name, uploaded_file in uploaded_files.items():

        if uploaded_file is None:
            continue

        label = field_name.replace("_", " ")

        try:
            is_valid, message = media_manager.validate_upload(
                uploaded_file
            )

        except Exception:
            logger.exception(
                "Upload validation failed for %s",
                field_name,
            )

            return JsonResponse(
                {
                    "success": False,
                    "message": f"We could not validate {label}.",
                },
                status=400,
            )

        if not is_valid:
            return JsonResponse(
                {
                    "success": False,
                    "message": f"Invalid {label}: {message}",
                },
                status=400,
            )

        try:
            uploaded_files[field_name] = media_manager.sanitize_upload(uploaded_file)
        except ValueError as exc:
            return JsonResponse(
                {"success": False, "message": f"Invalid {label}: {exc}"},
                status=400,
            )

    user_model_photo = uploaded_files["user_model_photo"]
    optional_files = {key: value for key, value in uploaded_files.items() if key != "user_model_photo"}

    # ------------------------------------------------------
    # STEP 6b: Validate styling options (these reach AI prompts)
    # ------------------------------------------------------
    cleaned_options = {}

    for option_name in ("gender", "occasion", "vibe", "weather"):

        is_valid_option, cleaned_value = clean_option(
            request.POST.get(option_name),
            StyleConsultation,
            option_name,
        )

        if not is_valid_option:
            return JsonResponse(
                {
                    "success": False,
                    "message": f"Invalid {option_name}.",
                },
                status=400,
            )

        cleaned_options[option_name] = cleaned_value

    # ------------------------------------------------------
    # STEP 7: Create consultation
    # ------------------------------------------------------
    try:
        consultation = StyleConsultation.objects.create(
            user=(
                request.user
                if request.user.is_authenticated
                else None
            ),
            gender=cleaned_options["gender"],
            occasion=cleaned_options["occasion"],
            vibe=cleaned_options["vibe"],
            weather=cleaned_options["weather"],
            user_model_photo=user_model_photo,
            **optional_files,
        )

    except Exception:
        logger.exception(
            "Style consultation creation failed"
        )

        return JsonResponse(
            {
                "success": False,
                "message": (
                    "We could not create your style consultation."
                ),
            },
            status=500,
        )

    # ------------------------------------------------------
    # STEP 8: Remember guest consultation ownership
    # ------------------------------------------------------
    if not request.user.is_authenticated:

        owned = request.session.get(
            "consultation_ids", []
        )

        owned.append(consultation.id)

        request.session["consultation_ids"] = owned
        request.session.modified = True

    # ------------------------------------------------------
    # STEP 9: Create job and consume credit atomically
    # ------------------------------------------------------
    guest_trial_used = False

    try:

        with transaction.atomic():

            job, created = (
                JobQueue.create_style_generation_job(
                    consultation,
                    payload={
                        "credit_charged": False,
                        "credit_refunded": False,
                        "credit_type": "generation",
                    },
                )
            )

            # Charge only when a NEW job is created.
            if created:

                if request.user.is_authenticated:

                    credit_result = (
                        CreditManager.consume_generation(
                            request.user
                        )
                    )

                    if credit_result is None:
                        raise ValueError(
                            "You have no generation credits remaining."
                        )

                    # Signup generation is free.
                    # Only purchased credits are refundable.
                    job.payload = {
                        "credit_charged": (
                            credit_result == "credit"
                        ),
                        "credit_refunded": False,
                        "credit_type": "generation",
                        "generation_source": credit_result,
                    }

                    job.save(
                        update_fields=["payload"]
                    )

                else:

                    guest_trial_used = True

                    job.payload = {
                        "credit_charged": False,
                        "credit_refunded": False,
                        "credit_type": "generation",
                        "generation_source": "guest",
                    }

                    job.save(
                        update_fields=["payload"]
                    )

        # Reserve the guest trial after the database transaction.
        if guest_trial_used:

            request.session["free_generation_used"] = True
            request.session.modified = True

    except ValueError as error:

        return JsonResponse(
            {
                "success": False,
                "requires_upgrade": True,
                "message": str(error),
            },
            status=403,
        )

    except Exception:

        logger.exception(
            "Style generation job creation or credit deduction failed"
        )

        return JsonResponse(
            {
                "success": False,
                "message": (
                    "Your images were uploaded, but we could not "
                    "start style generation."
                ),
            },
            status=500,
        )

    # ------------------------------------------------------
    # STEP 10: Return loading page URL
    # ------------------------------------------------------
    return JsonResponse(
        {
            "success": True,
            "redirect_url": reverse(
                "result_view",
                kwargs={
                    "consultation_id": consultation.id,
                },
            ),
        }
    )

# ==========================================================
# Result View
# ==========================================================

def result_view(request, consultation_id):

    consultation = get_consultation_for_request(request, consultation_id)

    generated_look = (
        GeneratedLook.objects
        .filter(consultation=consultation)
        .order_by("-created_at")
        .first()
    )

    if generated_look is None:
        return render(request, "loading.html", {"consultation": consultation})

    # Guest has successfully completed their complimentary session.
    if not request.user.is_authenticated:
        request.session["free_generation_used"] = True
        request.session.modified = True

    return render(
        request,
        "result.html",
        {
            "consultation": consultation,
            "generated_look": generated_look,
        },
    )


# ==========================================================
# Generate Style Evolution
# ==========================================================



def generate_style_evolution(request):

    if request.method != "POST":
        return JsonResponse(
            {
                "success": False,
                "message": "POST request required.",
            },
            status=405,
        )

    # ------------------------------------------------------
    # STEP 1: Abuse protection
    # ------------------------------------------------------
    if is_rate_limited(request):
        return rate_limited_response()

    # ------------------------------------------------------
    # STEP 2: Validate consultation ID
    # ------------------------------------------------------
    raw_id = request.POST.get("consultation_id", "")

    if not str(raw_id).isdigit():
        return JsonResponse(
            {
                "success": False,
                "message": "Invalid consultation.",
            },
            status=400,
        )

    # ------------------------------------------------------
    # STEP 3: Verify consultation ownership
    # ------------------------------------------------------
    consultation = get_consultation_for_request(
        request,
        int(raw_id),
    )

    try:

        is_valid_option, style_preference = clean_option(
            request.POST.get("style_preference", "minimal"),
            EvolvedLook,
            "style_preference",
        )

        if not is_valid_option:
            return JsonResponse(
                {
                    "success": False,
                    "message": "Invalid style preference.",
                },
                status=400,
            )

        style_preference = style_preference or "minimal"

        raw_extras = request.POST.getlist("extras[]")

        if len(raw_extras) > MAX_EXTRAS:
            return JsonResponse(
                {
                    "success": False,
                    "message": "Too many extras selected.",
                },
                status=400,
            )

        extras = []

        for raw_extra in raw_extras:

            is_valid_option, cleaned_extra = clean_option(raw_extra)

            if not is_valid_option:
                return JsonResponse(
                    {
                        "success": False,
                        "message": "Invalid extra selected.",
                    },
                    status=400,
                )

            if cleaned_extra:
                extras.append(cleaned_extra)

        guest_trial_used = False

        # --------------------------------------------------
        # STEP 4: Create job and consume credit atomically
        # --------------------------------------------------
        with transaction.atomic():

            # Lock consultation to prevent duplicate jobs.
            locked_consultation = (
                StyleConsultation.objects
                .select_for_update()
                .get(pk=consultation.pk)
            )

            # Reuse existing active job if one exists.
            job, created = (
                JobQueue.create_style_evolution_job(
                    consultation=locked_consultation,
                    style_preference=style_preference,
                    extras=extras,
                )
            )

            # Only charge when a new job is created.
            if created:

                if request.user.is_authenticated:

                    credit_result = (
                        CreditManager.consume_style_evolution(
                            request.user,
                        )
                    )

                    if credit_result is None:
                        raise ValueError(
                            "You need at least one credit "
                            "to use Style Evolution."
                        )

                    # Record the purchased credit deduction.
                    job.payload = {
                        **(job.payload or {}),
                        "credit_charged": (
                            credit_result == "credit"
                        ),
                        "credit_refunded": False,
                        "credit_type": "style_evolution",
                        "generation_source": credit_result,
                    }

                    job.save(
                        update_fields=["payload"]
                    )

                else:

                    # Guest complimentary trial.
                    if request.session.get(
                        "free_evolution_used",
                        False,
                    ):
                        raise ValueError(
                            "Your complimentary Style Evolution "
                            "has already been used. Please sign up."
                        )

                    guest_trial_used = True

                    job.payload = {
                        **(job.payload or {}),
                        "credit_charged": False,
                        "credit_refunded": False,
                        "credit_type": "style_evolution",
                        "generation_source": "guest",
                    }

                    job.save(
                        update_fields=["payload"]
                    )

                # Update consultation status only for new jobs.
                locked_consultation.style_evolution_status = (
                    "processing"
                )

                locked_consultation.save(
                    update_fields=[
                        "style_evolution_status"
                    ]
                )

        # --------------------------------------------------
        # STEP 5: Reserve guest trial after transaction
        # --------------------------------------------------
        if guest_trial_used:
            request.session["free_evolution_used"] = True
            request.session.modified = True

        # --------------------------------------------------
        # STEP 6: Return response
        # --------------------------------------------------
        return JsonResponse(
            {
                "success": True,
                "status": "processing",
                "job_id": job.id,
                "reused": not created,
            }
        )

    except ValueError as error:

        return JsonResponse(
            {
                "success": False,
                "message": str(error),
                "requires_upgrade": True,
            },
            status=402,
        )

    except Exception:

        logger.exception(
            "Style evolution failed to start"
        )

        return JsonResponse(
            {
                "success": False,
                "status": "failed",
                "message": (
                    "We couldn't start Style Evolution. "
                    "Please try again."
                ),
            },
            status=500,
        )


# ==========================================================
# Generation Status
# ==========================================================

def generation_status(request, consultation_id):

    consultation = get_consultation_for_request(request, consultation_id)

    generated_look = (
        GeneratedLook.objects
        .filter(consultation=consultation)
        .order_by("-created_at")
        .first()
    )

    if generated_look is not None:
        return JsonResponse({"completed": True, "status": "completed"})

    job = (
        Job.objects
        .filter(
            consultation=consultation,
            job_type=JobType.STYLE_GENERATION,
        )
        .order_by("-created_at")
        .first()
    )

    if job is None:
        return JsonResponse({"completed": False, "status": "pending"})

    if job.job_status == JobStatus.FAILED:
        return JsonResponse(
            {
                "completed": False,
                "status": "failed",
                "message": job.error_message or "Style generation failed.",
            }
        )

    if job.job_status == JobStatus.COMPLETED:
        return JsonResponse(
            {
                "completed": False,
                "status": "failed",
                "message": (
                    "Style generation finished, "
                    "but no generated look was found."
                ),
            }
        )

    if job.job_status == JobStatus.RUNNING:
        return JsonResponse({"completed": False, "status": "processing"})

    return JsonResponse({"completed": False, "status": "pending"})


# ==========================================================
# Style Evolution Status
# ==========================================================

def style_evolution_status(request, consultation_id):

    consultation = get_consultation_for_request(request, consultation_id)

    evolved = (
        EvolvedLook.objects
        .filter(generated_look__consultation=consultation)
        .order_by("-created_at")
        .first()
    )

    if evolved is not None:
        return JsonResponse(
            {
                "completed": True,
                "status": "completed",
                "generated_image": evolved.evolved_image.url,
                "reasoning": evolved.reasoning,
                "added_items": evolved.added_items,
            }
        )

    job = (
        Job.objects
        .filter(
            consultation=consultation,
            job_type=JobType.STYLE_EVOLUTION,
        )
        .order_by("-created_at")
        .first()
    )

    if consultation.style_evolution_status == "failed":
        return JsonResponse(
            {
                "completed": False,
                "status": "failed",
                "message": (
                    job.error_message
                    if job and job.error_message
                    else "Style evolution failed."
                ),
            }
        )

    if job is None:
        return JsonResponse({"completed": False, "status": "pending"})

    if job.job_status == JobStatus.FAILED:
        return JsonResponse(
            {
                "completed": False,
                "status": "failed",
                "message": job.error_message or "Style evolution failed.",
            }
        )

    if job.job_status == JobStatus.COMPLETED:
        return JsonResponse(
            {
                "completed": False,
                "status": "failed",
                "message": (
                    "Style evolution finished, "
                    "but no evolved look was found."
                ),
            }
        )

    if job.job_status == JobStatus.RUNNING:
        return JsonResponse({"completed": False, "status": "processing"})

    return JsonResponse({"completed": False, "status": "pending"})


# ==========================================================
# Payments (Razorpay) - SAFE, IDEMPOTENT CREDIT SETTLEMENT
# ==========================================================

def _settle_razorpay_payment(
    order_id,
    payment_entity,
    signature="",
    user_id=None,
):
    """
    Single settlement function for all Razorpay payment methods.
    A successfully paid order can only credit the wallet once.
    """

    if not isinstance(payment_entity, dict):
        return False, "Invalid payment data."

    payment_id = payment_entity.get("id")

    if not order_id or not payment_id:
        return False, "Missing order or payment ID."

    if payment_entity.get("order_id") != order_id:
        return False, "Payment/order mismatch."

    if payment_entity.get("status") != "captured":
        return False, "Payment has not been captured."

    if payment_entity.get("currency") != "INR":
        return False, "Payment currency mismatch."

    try:
        amount = int(payment_entity.get("amount"))
    except (TypeError, ValueError):
        return False, "Invalid payment amount."

    with transaction.atomic():
        payment = (
            Payment.objects
            .select_for_update()
            .filter(razorpay_order_id=order_id)
            .first()
        )

        if payment is None:
            return False, "Payment order not found."

        if user_id is not None and payment.user_id != user_id:
            return False, "Payment order not found."

        if amount != payment.amount:
            logger.warning(
                "Razorpay amount mismatch for order %s",
                order_id,
            )
            return False, "Payment amount mismatch."

        if payment.status == "paid":
            if payment.razorpay_payment_id == payment_id:
                return True, "Payment already processed."

            logger.error(
                "Payment ID mismatch for already-paid order %s. "
                "Stored payment ID: %s; incoming payment ID: %s",
                order_id,
                payment.razorpay_payment_id,
                payment_id,
            )
            return False, "This order is already linked to a different payment."

        duplicate_payment = (
            Payment.objects
            .filter(razorpay_payment_id=payment_id)
            .exclude(pk=payment.pk)
            .exists()
        )

        if duplicate_payment:
            logger.error(
                "Razorpay payment ID %s is already linked.",
                payment_id,
            )
            return False, "Payment has already been processed."

        payment.razorpay_payment_id = payment_id

        if signature:
            payment.razorpay_signature = signature

        payment.status = "paid"
        payment.paid_at = timezone.now()

        payment.save(
            update_fields=[
                "razorpay_payment_id",
                "razorpay_signature",
                "status",
                "paid_at",
            ]
        )

        CreditManager.add_credits(
            payment.user,
            payment.credits,
        )

        logger.info(
            "Successfully credited %s credits for order %s.",
            payment.credits,
            order_id,
        )

    return True, "Payment processed successfully."



def _fetch_settleable_payment(client, payment_id, expected_amount=None, attempts=3):
    """
    Fetch a Razorpay payment and make sure it is captured.

    Right after checkout a payment is often still "authorized". If the
    account is not on auto-capture, or capture is just slow, waiting for
    it is what makes credits appear only after a manual refresh. So an
    authorized payment is captured explicitly (for the exact order
    amount), then re-fetched.
    """
    payment = client.payment.fetch(payment_id)

    for attempt in range(attempts):
        status = payment.get("status")

        if status == "captured":
            return payment

        if status == "authorized":
            try:
                amount = int(expected_amount or payment.get("amount"))
                client.payment.capture(
                    payment_id,
                    amount,
                    {"currency": payment.get("currency") or "INR"},
                )
            except Exception:
                # Already captured by auto-capture, or a transient error.
                # Re-fetching below tells us which.
                logger.info(
                    "Capture call for payment %s did not succeed; re-fetching.",
                    payment_id,
                )
        elif status in ("failed", "refunded"):
            return payment

        if attempt < attempts - 1:
            time.sleep(1)

        payment = client.payment.fetch(payment_id)

    return payment


def sync_one_pending_payment(payment):
    """
    Reconcile one pending order, throttled to avoid repeated gateway calls.

    Returns True only if this call credited the order.
    """
    if payment.status != "created":
        return False

    cache_key = "styriva:payment-sync:" + hashlib.sha256(
        payment.razorpay_order_id.encode("utf-8")
    ).hexdigest()
    try:
        # The pricing page polls every two seconds after checkout. Ask
        # Razorpay at most once per order every 3 seconds.
        if not cache.add(cache_key, "1", timeout=3):
            return False
    except Exception:
        # Fail open: if the throttle cache is down we still must reconcile,
        # otherwise a paid order would never be credited.
        logger.exception("Payment sync throttle cache is unavailable.")

    try:
        client = razorpay_client()
        result = client.order.payments(payment.razorpay_order_id)

        for item in result.get("items", []):
            if (
                item.get("order_id") != payment.razorpay_order_id
                or item.get("currency") != "INR"
                or item.get("amount") != payment.amount
            ):
                continue

            if item.get("status") == "authorized":
                item = _fetch_settleable_payment(
                    client,
                    item.get("id"),
                    expected_amount=payment.amount,
                    attempts=2,
                )

            if item.get("status") != "captured":
                continue

            success, message = _settle_razorpay_payment(
                order_id=payment.razorpay_order_id,
                payment_entity=item,
                user_id=payment.user_id,
            )
            if success:
                logger.info(
                    "Payment sync for order %s: %s",
                    payment.razorpay_order_id,
                    message,
                )
            return bool(success)
    except Exception:
        logger.exception(
            "Payment sync failed for order %s.",
            payment.razorpay_order_id,
        )
    return False


def sync_pending_payments(user):
    """
    Recover captured payments for a user's recent pending orders.

    Returns the order IDs that were credited by this call.
    """
    # Only recent orders: abandoned checkouts must not slow every
    # pricing page load with a gateway call each.
    pending = Payment.objects.filter(
        user=user,
        status="created",
        created_at__gte=timezone.now() - timedelta(hours=24),
    ).order_by("-pk")[:3]

    settled = []
    for payment in pending:
        if sync_one_pending_payment(payment):
            settled.append(payment.razorpay_order_id)
    return settled


@never_cache
def premium_pricing(request):
    """Render a fresh wallet/payment state after checkout returns."""
    payment_state = ""
    order_id = request.GET.get("order_id", "").strip()

    if request.user.is_authenticated:
        # Reconcile captured orders before rendering the wallet balance.
        settled_now = sync_pending_payments(request.user)
        if not order_id and settled_now:
            # Customer came back without the order in the URL (payment
            # finished in another tab/app). Still show the success popup.
            order_id = settled_now[0]
            logger.info("Pricing page credited order %s without order_id in URL.", order_id)
        if order_id:
            payment = Payment.objects.filter(
                user=request.user,
                razorpay_order_id=order_id,
            ).first()
            if payment and payment.status == "paid":
                payment_state = "success"
            elif payment and payment.status == "failed":
                payment_state = "failed"
            elif payment and request.GET.get("payment") == "failed":
                payment_state = "failed"
            elif payment:
                payment_state = "pending"
            else:
                payment_state = "verification"
    elif request.GET.get("payment"):
        payment_state = "signin"

    return render(
        request,
        "pricing.html",
        {
            "payment_state": payment_state,
            "payment_order_id": order_id,
        },
    )


@login_required
@never_cache
def payment_status(request):
    """Return the status and wallet balance for this user's exact order."""
    order_id = request.GET.get("order_id", "").strip()
    if not order_id:
        logger.warning(
            "Payment status requested without order_id (user_id=%s, referer_present=%s).",
            request.user.pk,
            bool(request.META.get("HTTP_REFERER")),
        )
        response = JsonResponse(
            {"paid": False, "status": "missing_order"},
            status=200,
        )
        response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return response

    payment = Payment.objects.filter(
        user=request.user,
        razorpay_order_id=order_id,
    ).first()

    if payment and payment.status == "created":
        sync_one_pending_payment(payment)
        payment.refresh_from_db()

    credits = Profile.objects.get(user=request.user).credits
    response = JsonResponse({
        "paid": bool(payment and payment.status == "paid"),
        "status": payment.status if payment else "not_found",
        "credits": credits,
    })
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@login_required
@require_POST
def create_razorpay_order(request):
    plan_key = request.POST.get("plan")
    plan = RAZORPAY_PLANS.get(plan_key)

    if not plan:
        return JsonResponse(
            {
                "success": False,
                "message": "Invalid plan selected.",
            },
            status=400,
        )

    try:
        client = razorpay_client()

        receipt = (
            f"styriva_{request.user.id}_"
            f"{timezone.now().timestamp()}"
        )

        razorpay_order = client.order.create({
            "amount": plan["amount"],
            "currency": "INR",
            "receipt": receipt,
        })

        order_id = razorpay_order.get("id")

        if not order_id:
            raise ValueError(
                "Razorpay did not return an order ID."
            )

        Payment.objects.create(
            user=request.user,
            plan=plan_key,
            amount=plan["amount"],
            credits=plan["credits"],
            razorpay_order_id=order_id,
            status="created",
        )

        return JsonResponse({
            "success": True,
            "order_id": order_id,
            "amount": plan["amount"],
            "currency": "INR",
            "key_id": settings.RAZORPAY_KEY_ID,
            "plan": plan_key,
            "credits": plan["credits"],
        })

    except Exception:
        logger.exception("Razorpay order creation failed.")

        return JsonResponse(
            {
                "success": False,
                "message": (
                    "We could not create your payment order. "
                    "Please try again."
                ),
            },
            status=500,
        )


@login_required
@require_POST
def verify_razorpay_payment(request):
    order_id = request.POST.get("razorpay_order_id")
    payment_id = request.POST.get("razorpay_payment_id")
    signature = request.POST.get("razorpay_signature")

    if not all([order_id, payment_id, signature]):
        return JsonResponse(
            {
                "success": False,
                "message": "Missing payment information.",
            },
            status=400,
        )

    payment_record = Payment.objects.filter(
        razorpay_order_id=order_id,
        user=request.user,
    ).first()

    if payment_record is None:
        return JsonResponse(
            {
                "success": False,
                "message": "Payment order not found.",
            },
            status=404,
        )

    try:
        client = razorpay_client()

        client.utility.verify_payment_signature({
            "razorpay_order_id": order_id,
            "razorpay_payment_id": payment_id,
            "razorpay_signature": signature,
        })

        razorpay_payment = _fetch_settleable_payment(
            client,
            payment_id,
            expected_amount=payment_record.amount,
        )

        if razorpay_payment.get("id") != payment_id:
            return JsonResponse(
                {
                    "success": False,
                    "message": "Payment ID mismatch.",
                },
                status=400,
            )

        success, message = _settle_razorpay_payment(
            order_id=order_id,
            payment_entity=razorpay_payment,
            signature=signature,
            user_id=request.user.id,
        )

        if not success:
            return JsonResponse(
                {
                    "success": False,
                    "message": message,
                },
                status=400,
            )

        credits = Profile.objects.get(
            user=request.user
        ).credits

        return JsonResponse({
            "success": True,
            "message": message,
            "credits": credits,
        })

    except razorpay.errors.SignatureVerificationError:
        return JsonResponse(
            {
                "success": False,
                "message": "Invalid payment signature.",
            },
            status=400,
        )

    except Exception:
        logger.exception(
            "Razorpay payment verification failed."
        )

        return JsonResponse(
            {
                "success": False,
                "message": (
                    "We could not verify your payment. "
                    "Please check your payment status before trying again."
                ),
            },
            status=500,
        )


@csrf_exempt
@require_POST
def razorpay_callback(request):
    """Verify the hosted-checkout return, settle once, and show its state."""
    order_id = request.POST.get("razorpay_order_id", "").strip()
    payment_id = request.POST.get("razorpay_payment_id", "").strip()
    signature = request.POST.get("razorpay_signature", "").strip()

    logger.info(
        "Razorpay callback hit (order_id=%s, has_payment_id=%s, has_signature=%s).",
        order_id,
        bool(payment_id),
        bool(signature),
    )

    def return_to_premium(state):
        params = {"payment": state}
        if order_id:
            params["order_id"] = order_id
        return redirect(f"{reverse('premium')}?{urlencode(params)}")

    if request.POST.get("error[code]") or request.POST.get("error[description]"):
        # Customer cancelled or the bank declined. Nothing is changed in the
        # database: if money is somehow captured later, the webhook/sync
        # path still settles the order.
        logger.info("Razorpay checkout reported a failure for order %s.", order_id)
        return return_to_premium("failed")

    if not all([order_id, payment_id, signature]):
        logger.warning("Razorpay callback returned incomplete payment data.")
        return return_to_premium("verification")

    try:
        client = razorpay_client()
        client.utility.verify_payment_signature({
            "razorpay_order_id": order_id,
            "razorpay_payment_id": payment_id,
            "razorpay_signature": signature,
        })

        expected_amount = (
            Payment.objects
            .filter(razorpay_order_id=order_id)
            .values_list("amount", flat=True)
            .first()
        )
        razorpay_payment = _fetch_settleable_payment(
            client,
            payment_id,
            expected_amount=expected_amount,
        )

        if razorpay_payment.get("id") != payment_id:
            logger.warning(
                "Razorpay callback payment ID mismatch for order %s.",
                order_id,
            )
            return return_to_premium("verification")

        success, message = _settle_razorpay_payment(
            order_id=order_id,
            payment_entity=razorpay_payment,
            signature=signature,
        )
        if not success:
            logger.warning(
                "Razorpay callback did not settle order %s: %s",
                order_id,
                message,
            )
            return return_to_premium("pending")

        return return_to_premium("success")

    except razorpay.errors.SignatureVerificationError:
        logger.warning(
            "Razorpay callback signature verification failed for order %s.",
            order_id,
        )
        return return_to_premium("verification")
    except Exception:
        logger.exception("Razorpay callback failed for order %s.", order_id)
        return return_to_premium("pending")


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    """Verify and process trusted Razorpay payment events."""

    webhook_secret = getattr(
        settings,
        "RAZORPAY_WEBHOOK_SECRET",
        "",
    )

    if not webhook_secret:
        logger.error(
            "Razorpay webhook rejected: webhook secret is not configured."
        )
        return HttpResponse(status=503)

    signature = request.headers.get(
        "X-Razorpay-Signature",
        "",
    )

    try:
        body = request.body.decode("utf-8")
    except UnicodeDecodeError:
        return HttpResponse(status=400)

    try:
        client = razorpay_client()

        client.utility.verify_webhook_signature(
            body,
            signature,
            webhook_secret,
        )

    except Exception:
        logger.warning(
            "Razorpay webhook signature verification failed."
        )
        return HttpResponse(status=400)

    try:
        event = json.loads(body)
    except json.JSONDecodeError:
        logger.warning("Razorpay webhook contained invalid JSON.")
        return HttpResponse(status=400)

    event_type = event.get("event")

    if event_type not in ("payment.captured", "order.paid"):
        return HttpResponse(status=200)

    payload = event.get("payload") or {}
    payment_data = payload.get("payment") or {}
    entity = payment_data.get("entity")

    if not isinstance(entity, dict):
        logger.warning(
            "Razorpay %s webhook did not contain payment details.",
            event_type,
        )
        return HttpResponse(status=500)

    order_id = entity.get("order_id")

    if not order_id:
        logger.warning(
            "Razorpay webhook did not contain an order ID."
        )
        return HttpResponse(status=500)

    try:
        success, message = _settle_razorpay_payment(
            order_id=order_id,
            payment_entity=entity,
        )

        if not success:
            logger.error(
                "Razorpay webhook settlement failed for order %s: %s",
                order_id,
                message,
            )
            if message == "Payment order not found.":
                # Not one of our orders (or not saved yet). Retrying forever
                # would only get the webhook disabled by Razorpay.
                return HttpResponse(status=200)
            return HttpResponse(status=500)

        logger.info(
            "Razorpay webhook processed for order %s: %s",
            order_id,
            message,
        )

        return HttpResponse(status=200)

    except Exception:
        logger.exception(
            "Unexpected error while settling Razorpay order %s.",
            order_id,
        )
        return HttpResponse(status=500)


# ==========================================================
# STYLE MY PIECE - PROGRESSIVE GENERATION
# ==========================================================

def get_piece_for_request(request, piece_id):
    """
    Return a PieceStyling record only if it belongs to the
    authenticated user or the guest session.
    """

    piece = get_object_or_404(PieceStyling, pk=piece_id)

    if request.user.is_authenticated:
        if piece.user_id != request.user.id:
            return None

    else:
        allowed_ids = request.session.get("style_my_piece_ids", [])

        if piece.user_id is not None or piece.id not in allowed_ids:
            return None

    return piece


def get_account_piece_look_usage(user):
    """
    Count completed looks and active jobs that have not
    produced a result yet. Avoid counting the same look twice.
    """

    completed_count = PieceStylingResult.objects.filter(
        piece_styling__user=user
    ).count()

    active_jobs = Job.objects.filter(
        piece_styling__user=user,
        job_type=JobType.PIECE_STYLING,
        job_status__in=[
            JobStatus.PENDING,
            JobStatus.RUNNING,
        ],
    )

    reserved_count = 0

    for job in active_jobs:
        look_number = (job.payload or {}).get("look_number")

        if look_number is None:
            reserved_count += 1
            continue

        result_exists = PieceStylingResult.objects.filter(
            piece_styling_id=job.piece_styling_id,
            order=look_number,
        ).exists()

        if not result_exists:
            reserved_count += 1

    return completed_count + reserved_count


# ----------------------------------------------------------
# Upload clothing and start first look
# ----------------------------------------------------------

def style_my_piece(request):

    if request.method != "POST":
        return render(request, "style_my_piece.html")

    if is_rate_limited(request):
        return rate_limited_response()

    # Guests get only one trial upload per session.
    if not request.user.is_authenticated:
        if request.session.get("style_my_piece_guest_trial_started"):
            return JsonResponse(
                {
                    "success": False,
                    "requires_signup": True,
                    "redirect_url": signup_url_with_next(
                        reverse("style_my_piece")
                    ),
                    "message": "Create an account to style more pieces.",
                },
                status=403,
            )

    # This endpoint accepts exactly one image field and no additional files.
    uploaded_field_names = set(request.FILES.keys())
    if getattr(request, "_styriva_upload_rejected", False):
        return JsonResponse(
            {
                "success": False,
                "message": getattr(
                    request,
                    "_styriva_upload_rejection_reason",
                    "The uploaded file exceeds the allowed limits.",
                ),
            },
            status=400,
        )
    if uploaded_field_names - {"garment_image"} or len(request.FILES.getlist("garment_image")) > 1:
        return JsonResponse(
            {"success": False, "message": "Please upload exactly one garment image."},
            status=400,
        )

    garment_image = request.FILES.get("garment_image")
    garment_type = request.POST.get("garment_type")

    if not garment_image or not garment_type:
        return JsonResponse(
            {
                "success": False,
                "message": "Please upload an image and select a clothing type.",
            },
            status=400,
        )

    allowed_types = [
        "top", "bottom", "dress", "outerwear",
        "shoes", "accessory", "other",
    ]

    if garment_type not in allowed_types:
        return JsonResponse(
            {
                "success": False,
                "message": "Please select a valid clothing type.",
            },
            status=400,
        )

    media_manager = MediaManager()
    batch_valid, batch_message = media_manager.validate_upload_batch(
        [garment_image],
        max_files=1,
        max_total_size=10 * 1024 * 1024,
    )
    if not batch_valid:
        return JsonResponse(
            {"success": False, "message": batch_message},
            status=400,
        )

    is_valid, message = media_manager.validate_upload(garment_image)

    if not is_valid:
        return JsonResponse(
            {"success": False, "message": message},
            status=400,
        )

    try:
        garment_image = media_manager.sanitize_upload(garment_image)
    except ValueError as exc:
        return JsonResponse({"success": False, "message": str(exc)}, status=400)

    # These options reach AI prompts, so validate before any charge.
    is_valid_option, occasion = clean_option(
        request.POST.get("occasion", ""),
        PieceStyling,
        "occasion",
    )

    if not is_valid_option:
        return JsonResponse(
            {"success": False, "message": "Invalid occasion."},
            status=400,
        )

    is_valid_option, style_preference = clean_option(
        request.POST.get("style_preference", ""),
        PieceStyling,
        "style_preference",
    )

    if not is_valid_option:
        return JsonResponse(
            {"success": False, "message": "Invalid style preference."},
            status=400,
        )

    raw_request_id = request.POST.get("client_request_id", "").strip()
    try:
        client_request_id = uuid.UUID(raw_request_id)
    except (ValueError, TypeError, AttributeError):
        client_request_id = uuid.uuid4()

    try:
        with transaction.atomic():

            credit_charged = False
            credits_remaining = 0

            # Lock the wallet first, then re-check the idempotency key.
            # If the phone retries after a slow/lost response, return the
            # original piece instead of charging for a duplicate upload.
            if request.user.is_authenticated:
                profile = Profile.objects.select_for_update().get(
                    user=request.user
                )
            else:
                profile = None

            existing_piece = PieceStyling.objects.filter(
                client_request_id=client_request_id,
                user=request.user if request.user.is_authenticated else None,
            ).first()

            if existing_piece:
                existing_job = Job.objects.filter(
                    piece_styling=existing_piece,
                    job_type=JobType.PIECE_STYLING,
                ).order_by("-created_at").first()

                return JsonResponse({
                    "success": True,
                    "message": "Your styling request is already in progress.",
                    "status": "processing" if existing_job and existing_job.job_status in [JobStatus.PENDING, JobStatus.RUNNING] else existing_piece.status,
                    "piece_id": existing_piece.id,
                    "job_id": existing_job.id if existing_job else None,
                    "next_look_number": existing_piece.next_look_number,
                    "credits_remaining": profile.credits if profile else 0,
                    "duplicate_request": True,
                })

            if request.user.is_authenticated:

                # Lock the account wallet to prevent simultaneous
                # uploads from bypassing the free allowance.
                # Profile row is already locked above.

                total_used_or_reserved = get_account_piece_look_usage(
                    request.user
                )

                # First six account-wide looks are free.
                if piece_generation_requires_credit(total_used_or_reserved):

                    credit_result = CreditManager.consume_piece_generation(
                        request.user
                    )

                    if credit_result is None:
                        return JsonResponse(
                            {
                                "success": False,
                                "requires_upgrade": True,
                                "credits_required": 1,
                                "credits_remaining": profile.credits,
                                "message": "You need one credit to generate another look.",
                            },
                            status=403,
                        )

                    credit_charged = True
                    credits_remaining = credit_result

                else:
                    credits_remaining = profile.credits

            # Create the uploaded piece.
            piece = PieceStyling.objects.create(
                client_request_id=client_request_id,
                user=request.user if request.user.is_authenticated else None,
                garment_image=garment_image,
                garment_type=garment_type,
                occasion=occasion,
                style_preference=style_preference,
            )

            # Queue its first look.
            job = JobQueue.create_piece_styling_job(
                piece,
                payload={
                    "look_number": 1,
                    "batch_number": 0,
                    "credit_charged": credit_charged,
                },
            )

            # Save guest ownership in the session.
            if not request.user.is_authenticated:
                allowed_ids = request.session.get(
                    "style_my_piece_ids", []
                )

                allowed_ids.append(piece.id)

                request.session["style_my_piece_ids"] = allowed_ids
                request.session["style_my_piece_guest_trial_started"] = True
                request.session.modified = True

        return JsonResponse(
            {
                "success": True,
                "message": "Your first look is starting!",
                "status": "processing",
                "piece_id": piece.id,
                "job_id": job.id,
                "next_look_number": 1,
                "credits_remaining": credits_remaining,
            }
        )

    except Exception:
        logger.exception("Style My Piece upload or job creation failed")

        return JsonResponse(
            {
                "success": False,
                "message": "We couldn't start styling. Please try again.",
            },
            status=500,
        )


# ----------------------------------------------------------
# Check Style My Piece generation status
# ----------------------------------------------------------


def piece_styling_status(request, piece_id):

    piece = get_piece_for_request(request, piece_id)

    if piece is None:
        return JsonResponse(
            {
                "success": False,
                "message": "Styling session not found.",
            },
            status=404,
        )

    results = piece.results.order_by("order")

    result_data = [
        {
            "id": result.id,
            "title": result.title,
            "description": result.description,
            "image_url": (
                result.generated_image.url
                if result.generated_image else None
            ),
            "order": result.order,
        }
        for result in results
    ]

    piece_jobs = Job.objects.filter(
        piece_styling=piece,
        job_type=JobType.PIECE_STYLING,
    )

    latest_job = piece_jobs.order_by("-created_at").first()

    active_job = piece_jobs.filter(
        job_status__in=[
            JobStatus.PENDING,
            JobStatus.RUNNING,
        ],
    ).exists()

    if active_job:
        status = "processing"
    elif latest_job and latest_job.job_status == JobStatus.FAILED:
        status = "failed"
    elif result_data:
        status = "completed"
    else:
        status = piece.status

    next_number = piece.next_look_number

    if request.user.is_authenticated:

        credits_remaining = request.user.profile.credits

        total_used_or_reserved = get_account_piece_look_usage(
            request.user
        )

        remaining_looks = max(
            0,
            FREE_PIECE_LOOKS - total_used_or_reserved,
        )

        next_requires_credit = (
            piece_generation_requires_credit(total_used_or_reserved)
        )

        next_requires_signup = False

    else:

        credits_remaining = 0

        remaining_looks = 0

        next_requires_signup = next_number > 1

        next_requires_credit = False

    return JsonResponse(
        {
            "success": True,
            "piece_id": piece.id,
            "status": status,
            "completed": status == "completed",
            "processing": active_job,
            "results": result_data,
            "look_count": len(result_data),
            "next_look_number": next_number,

            "remaining_looks": remaining_looks,

            "next_requires_credit": next_requires_credit,
            "next_requires_signup": next_requires_signup,

            "credits_remaining": credits_remaining,

            "credits_required": (
                1 if next_requires_credit else 0
            ),

            "can_generate_more": not active_job,

            "message": (
                latest_job.error_message
                if status == "failed" and latest_job
                else ""
            ),
        }
    )


@require_POST
def generate_next_piece_look(request, piece_id):

    if is_rate_limited(request):
        return rate_limited_response()

    piece = get_piece_for_request(request, piece_id)

    if piece is None:
        return JsonResponse(
            {
                "success": False,
                "message": "Styling session not found.",
            },
            status=404,
        )

    try:
        expected_number = int(
            request.POST.get("expected_look_number", "")
        )

        # Reject impossible look numbers BEFORE any credit is charged.
        if expected_number < 1 or expected_number > MAX_PIECE_LOOKS:
            raise ValueError

        with transaction.atomic():

            # Lock the account wallet first to serialize
            # generation checks across all uploaded garments.
            profile = None

            if request.user.is_authenticated:
                profile = Profile.objects.select_for_update().get(
                    user=request.user
                )

            locked_piece = (
                PieceStyling.objects
                .select_for_update()
                .get(pk=piece.id)
            )

            # Prevent outdated or duplicate requests.
            if expected_number != locked_piece.next_look_number:
                return JsonResponse(
                    {
                        "success": False,
                        "status": locked_piece.status,
                        "message": "Please refresh your results.",
                        "next_look_number": locked_piece.next_look_number,
                    },
                    status=409,
                )

            # Prevent multiple active jobs for this garment.
            existing_active_job = Job.objects.filter(
                piece_styling=locked_piece,
                job_type=JobType.PIECE_STYLING,
                job_status__in=[
                    JobStatus.PENDING,
                    JobStatus.RUNNING,
                ],
            ).first()

            if existing_active_job:
                return JsonResponse(
                    {
                        "success": True,
                        "status": "processing",
                        "job_id": existing_active_job.id,
                        "look_number": expected_number,
                        "message": "Your look is already being generated.",
                    }
                )

            # Guests can generate only their first look.
            if not request.user.is_authenticated and expected_number > 1:
                return JsonResponse(
                    {
                        "success": False,
                        "requires_signup": True,
                        "redirect_url": signup_url_with_next(
                            reverse("style_my_piece")
                        ),
                        "message": "Create an account to generate more looks.",
                    },
                    status=403,
                )

            credit_charged = False

            if request.user.is_authenticated:

                # Completed looks plus reserved (in-progress) looks
                # across every garment on this account.
                total_used_or_reserved = get_account_piece_look_usage(
                    request.user
                )

                # Check whether this exact look was already charged
                # and not refunded. Lock that job so a refund running
                # at the same moment cannot race with this retry.
                previous_charged_job = (
                    Job.objects
                    .select_for_update()
                    .filter(
                        piece_styling=locked_piece,
                        job_type=JobType.PIECE_STYLING,
                        payload__look_number=expected_number,
                        payload__credit_charged=True,
                    )
                    .exclude(payload__credit_refunded=True)
                    .order_by("-created_at")
                    .first()
                )

                already_charged = previous_charged_job is not None

                # First six account-wide looks are free.
                # Every additional look costs one credit.
                if piece_generation_requires_credit(total_used_or_reserved):

                    if not already_charged:

                        credit_result = (
                            CreditManager.consume_piece_generation(
                                request.user
                            )
                        )

                        if credit_result is None:
                            return JsonResponse(
                                {
                                    "success": False,
                                    "requires_upgrade": True,
                                    "credits_required": 1,
                                    "credits_remaining": profile.credits,
                                    "message": (
                                        "You need one credit to generate "
                                        "this look."
                                    ),
                                },
                                status=403,
                            )

                    else:
                        credit_result = profile.credits

                        # The earlier paid charge now belongs to this
                        # retry. Stop the old job from being refunded,
                        # otherwise one payment could be refunded twice.
                        previous_payload = (
                            previous_charged_job.payload or {}
                        )

                        if not previous_payload.get(
                            "credit_refund_skipped"
                        ):
                            previous_payload["credit_refund_skipped"] = (
                                "charge_reused_for_retry"
                            )

                            previous_charged_job.payload = previous_payload

                            previous_charged_job.save(
                                update_fields=["payload"]
                            )

                    credit_charged = True

                else:
                    credit_result = profile.credits

            else:
                credit_result = 0

            # Queue exactly one look.
            job = JobQueue.create_piece_styling_job(
                locked_piece,
                payload={
                    "look_number": expected_number,
                    "credit_charged": credit_charged,
                },
            )

            locked_piece.status = "processing"
            locked_piece.save(update_fields=["status"])

        return JsonResponse(
            {
                "success": True,
                "status": "processing",
                "job_id": job.id,
                "look_number": expected_number,
                "credits_remaining": credit_result,
                "message": "Your next look is being generated!",
            }
        )

    except ValueError:
        return JsonResponse(
            {
                "success": False,
                "message": "A valid look number is required.",
            },
            status=400,
        )

    except Exception:
        logger.exception(
            "Next Style My Piece look generation failed"
        )

        return JsonResponse(
            {
                "success": False,
                "message": (
                    "We couldn't start your next look. "
                    "Please try again."
                ),
            },
            status=500,
        )


# ==========================================================
# Static / Informational Pages
# ==========================================================

def privacy_policy(request):
    return render(request, "privacy.html")


def terms(request):
    return render(request, "terms.html")


def contact(request):
    return render(request, "contact.html")


def about_view(request):
    return render(request, "about.html")


def how_it_works_view(request):
    return render(request, "how_it_works.html")


def guides_view(request):
    return render(request, "guides.html")


def faq_view(request):
    return render(request, "faq.html")


def cookies_view(request):
    return render(request, "cookies.html")


def disclaimer_view(request):
    return render(request, "disclaimer.html")