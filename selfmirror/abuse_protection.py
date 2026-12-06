"""Shared-cache abuse protection for STYRIVA AI-generation endpoints.

The existing account/credit system remains the source of truth for what a
user is allowed to generate. This module adds short-window request throttles
so automated callers cannot rapidly exhaust AI, image, or worker resources.
"""

import hashlib
import logging
import re

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

# Per browser session and endpoint: permit normal multi-step styling.
SESSION_REQUEST_LIMIT = 12
# Per authenticated account and endpoint: session rotation cannot bypass it.
USER_REQUEST_LIMIT = 20
# Per client IP across all endpoints: retain a broad abuse-protection ceiling.
IP_REQUEST_LIMIT = 60
WINDOW_SECONDS = 60


def _client_ip(request):
    """Return the client IP using only a configured trusted proxy header.

    X-Forwarded-For is user-controllable unless the hosting proxy sanitizes it.
    It is therefore ignored unless TRUST_X_FORWARDED_FOR is explicitly enabled.
    """
    if getattr(settings, "TRUST_X_FORWARDED_FOR", False):
        forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded_for:
            candidate = forwarded_for.split(",", 1)[0].strip()
            if candidate:
                return candidate

    return request.META.get("REMOTE_ADDR", "").strip()


def _normalized_endpoint(request):
    """Normalize numeric resource IDs so each feature endpoint has one bucket."""
    path = getattr(request, "path", "/") or "/"
    return re.sub(r"/\d+(?=/|$)", "/<id>", path)


def _cache_key(scope, identifier, endpoint=None):
    digest = hashlib.sha256(str(identifier).encode("utf-8")).hexdigest()
    if scope == "ip":
        # Keep IP protection global, including across the two styling pipelines.
        return f"styriva:abuse:v3:ip:{digest}"
    endpoint_digest = hashlib.sha256(
        _normalized_endpoint(endpoint).encode("utf-8")
    ).hexdigest()[:16]
    return f"styriva:abuse:v3:{endpoint_digest}:{scope}:{digest}"


def _increment_window(key):
    """Atomically increment a counter whose expiry starts on first use."""
    if cache.add(key, 1, timeout=WINDOW_SECONDS):
        return 1

    try:
        return cache.incr(key)
    except ValueError:
        # The key may expire between add() and incr(). Re-create it safely.
        if cache.add(key, 1, timeout=WINDOW_SECONDS):
            return 1
        return cache.incr(key)


def is_rate_limited(request):
    """Return True if this request exceeds any session, account, or IP limit.

    If the configured cache is unavailable, fail closed. That prevents a cache
    outage from silently turning expensive AI endpoints into unlimited APIs.
    """
    try:
        session = request.session
        if not session.session_key:
            session.create()

        counters = [
            ("session", session.session_key, SESSION_REQUEST_LIMIT),
        ]

        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            counters.append(("user", user.pk, USER_REQUEST_LIMIT))

        ip_address = _client_ip(request)
        if ip_address:
            counters.append(("ip", ip_address, IP_REQUEST_LIMIT))

        exceeded = False
        for scope, identifier, limit in counters:
            count = _increment_window(
                _cache_key(scope, identifier, request)
            )
            if count > limit:
                exceeded = True

        return exceeded

    except Exception:
        logger.exception("STYRIVA abuse-protection cache is unavailable")
        return True
