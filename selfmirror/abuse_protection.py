"""Shared-cache abuse protection for STYRIVA AI-generation endpoints.

The existing account/credit system remains the source of truth for what a
user is allowed to generate. This module adds short-window request throttles
so automated callers cannot rapidly exhaust AI, image, or worker resources.
"""

import hashlib
import logging

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

# Per browser session: preserves the existing 5 requests / 60 seconds rule.
SESSION_REQUEST_LIMIT = 5
# Per authenticated account: prevents bypass by opening fresh sessions.
USER_REQUEST_LIMIT = 8
# Per client IP: limits anonymous/session-reset abuse across browsers.
IP_REQUEST_LIMIT = 30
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


def _cache_key(scope, identifier):
    digest = hashlib.sha256(str(identifier).encode("utf-8")).hexdigest()
    return f"styriva:abuse:v2:{scope}:{digest}"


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
            count = _increment_window(_cache_key(scope, identifier))
            if count > limit:
                exceeded = True

        return exceeded

    except Exception:
        logger.exception("STYRIVA abuse-protection cache is unavailable")
        return True
