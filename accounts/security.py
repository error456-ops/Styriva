"""Database-backed throttling for account authentication endpoints.

Only keyed hashes are stored; raw email addresses and IP addresses are never
persisted in this table. The database makes counters shared across web workers.
"""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .models import AuthThrottleBucket


def client_ip(request):
    """Get the peer IP, trusting X-Forwarded-For only when explicitly enabled.

    Enable TRUST_X_FORWARDED_FOR only if the Railway proxy strips client-supplied
    forwarding headers and writes its own trusted value.
    """
    if getattr(settings, "TRUST_X_FORWARDED_FOR", False):
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded:
            candidate = forwarded.split(",", 1)[0].strip()
            if candidate:
                return candidate
    return request.META.get("REMOTE_ADDR", "").strip() or "unknown"


def _bucket_key(scope, identifier):
    value = f"{scope}:{identifier}"
    return salted_hmac("styriva.accounts.auth-throttle", value).hexdigest()


def is_blocked(scope, identifier):
    key = _bucket_key(scope, identifier)
    bucket = AuthThrottleBucket.objects.filter(pk=key).only("blocked_until").first()
    return bool(bucket and bucket.blocked_until and bucket.blocked_until > timezone.now())


def record_attempt(scope, identifier, *, limit, window_seconds, block_seconds):
    """Record an attempt atomically; return False when the caller is blocked."""
    key = _bucket_key(scope, identifier)
    now = timezone.now()

    with transaction.atomic():
        AuthThrottleBucket.objects.get_or_create(
            key=key,
            defaults={"attempts": 0, "window_started_at": now},
        )
        bucket = AuthThrottleBucket.objects.select_for_update().get(pk=key)

        if bucket.blocked_until and bucket.blocked_until > now:
            return False

        if now - bucket.window_started_at >= timedelta(seconds=window_seconds):
            bucket.attempts = 0
            bucket.window_started_at = now
            bucket.blocked_until = None

        bucket.attempts += 1
        allowed = bucket.attempts <= limit
        if not allowed:
            bucket.blocked_until = now + timedelta(seconds=block_seconds)

        bucket.save(update_fields=[
            "attempts", "window_started_at", "blocked_until", "updated_at"
        ])
        return allowed


def login_is_blocked(request, email):
    ip = client_ip(request)
    pair = f"{ip}|{(email or '').strip().lower()}"
    return (
        is_blocked("login-ip", ip)
        or is_blocked("login-pair", pair)
    )


def record_login_failure(request, email):
    ip = client_ip(request)
    pair = f"{ip}|{(email or '').strip().lower()}"
    ip_allowed = record_attempt(
        "login-ip", ip, limit=30, window_seconds=900, block_seconds=900
    )
    pair_allowed = record_attempt(
        "login-pair", pair, limit=8, window_seconds=900, block_seconds=900
    )
    return not (ip_allowed and pair_allowed)


def clear_login_pair(request, email):
    """Clear the pair-specific failures after successful authentication."""
    ip = client_ip(request)
    pair = f"{ip}|{(email or '').strip().lower()}"
    AuthThrottleBucket.objects.filter(pk=_bucket_key("login-pair", pair)).delete()


def signup_attempt_allowed(request):
    """Allow at most 10 signup submissions per peer IP per hour."""
    return record_attempt(
        "signup-ip", client_ip(request),
        limit=10, window_seconds=3600, block_seconds=3600,
    )
