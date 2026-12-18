#!/usr/bin/env python3
"""Network resilience helpers: error classification and retry with backoff.

IMAP/SMTP operations in this app run on background threads via
``lookout.worker.run_async``.  Transient network problems (dead Wi-Fi, VPN
blips, Gmail hiccups, connection resets) should not surface as scary
errors or force the user to click Retry — :func:`with_retries` absorbs
them with exponential backoff, and :func:`is_network_error` lets the UI
decide between a quiet status-bar note and a modal dialog.
"""

import functools
import imaplib
import time


# Substrings that mark an imaplib error as "your credentials are wrong"
# rather than a transient problem. Retrying those is pointless.
_AUTH_HINTS = (
    "authenticationfailed",
    "authentication failed",
    "login failed",
    "invalid credentials",
    "invalid password",
    "username",
    "application-specific password",
    "app password",
    "2-step verification",
    "less secure",
)


def is_network_error(exc):
    """True when ``exc`` looks like a transient connection problem.

    Socket-level failures (OSError and its subclasses — ConnectionError,
    TimeoutError, ssl.SSLError, socket.gaierror) and IMAP server aborts
    are retried.  IMAP protocol errors are retried too, *unless* they
    look like authentication problems, which need the user, not a retry.
    """
    if isinstance(exc, OSError):
        return True
    if isinstance(exc, imaplib.IMAP4.abort):
        return True
    if isinstance(exc, imaplib.IMAP4.error):
        text = str(exc).lower()
        return not any(hint in text for hint in _AUTH_HINTS)
    return False


def with_retries(func, attempts=4, base_delay=0.7, max_delay=8.0):
    """Wrap ``func`` so transient network failures retry with backoff.

    Delays grow exponentially (base_delay, 2x, 4x, ...) capped at
    max_delay; only :func:`is_network_error` exceptions are retried —
    anything else (including auth failures) is raised immediately.  The
    original exception from the last attempt propagates to the caller.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        delay = base_delay
        for attempt in range(attempts):
            try:
                return func(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - classified below
                if not is_network_error(exc) or attempt == attempts - 1:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, max_delay)

    return wrapper