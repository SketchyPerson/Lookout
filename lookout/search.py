#!/usr/bin/env python3
"""Translate the inbox search-box query into IMAP SEARCH criteria.

Supported syntax (field names are case-insensitive):

    from:alice            messages from alice
    to:bob                messages addressed to bob
    subject:invoice        messages with "invoice" in the subject
    before:2026-01-01     messages dated before a date
    after:2026-01-01      messages dated after a date
    plain words            full-text search (SEEN-agnostic)

Values containing spaces must be quoted: ``from:"john smith"``.

Combination rules: bare words are OR-ed together (like Gmail's search
box), and field clauses are AND-ed with each other.  An empty query
returns ``None``, meaning "no search" (the caller uses SEARCH ALL).

Raises :class:`ValueError` with a friendly message for queries the user
can fix (unbalanced quotes, unrecognized dates).
"""

import re
import shlex
from datetime import datetime

# Field aliases the user may type, mapped to IMAP SEARCH keys.
_FIELDS = {
    "from": "FROM",
    "sender": "FROM",
    "to": "TO",
    "subject": "SUBJECT",
    "subj": "SUBJECT",
    "before": "BEFORE",
    "after": "AFTER",
    "since": "AFTER",
}

# Date formats accepted after before:/after:; output is IMAP's canonical
# d-mmm-yyyy (e.g. 01-Jan-2026), which every server understands.
_DATE_FORMATS = (
    "%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%b %d %Y",
    "%d-%B-%Y", "%d %B %Y", "%B %d %Y", "%Y/%m/%d",
)


def _quote(value):
    """Quote a value for an IMAP quoted string, escaping specials."""
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"%s"' % value


def _parse_date(value):
    """Accept a few common date spellings; return the IMAP canonical form."""
    value = value.strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).strftime("%d-%b-%Y")
        except ValueError:
            continue
    raise ValueError(
        'Could not understand the date "%s" — try YYYY-MM-DD '
        "(e.g. 2026-01-01) or 01-Jan-2026." % value)


def tokenize(query):
    """Split a search-box query into (field, value) pairs.

    ``field`` is the IMAP SEARCH key (FROM/TO/SUBJECT/BEFORE/AFTER) or
    the empty string for bare words.  Raises ValueError for malformed
    queries so the UI can show a hint instead of failing obscurely.
    """
    try:
        tokens = shlex.split(query, posix=True)
    except ValueError as exc:
        raise ValueError('Search query is malformed (%s) — '
                         'check your quotes.' % exc) from exc
    pairs = []
    for token in tokens:
        if not token:
            continue
        match = re.match(r"^([A-Za-z]+):(.*)$", token, re.DOTALL)
        if match and match.group(1).lower() in _FIELDS:
            key = _FIELDS[match.group(1).lower()]
            value = match.group(2).strip()
            if not value:
                raise ValueError('"%s:" needs a value after the colon.'
                                 % match.group(1))
            if key in ("BEFORE", "AFTER"):
                value = _parse_date(value)
            pairs.append((key, value))
        else:
            pairs.append(("", token))
    return pairs


def build_criteria(query):
    """Return an IMAP SEARCH criteria string for ``query``.

    ``None`` means "search nothing special" (the caller uses SEARCH ALL).
    """
    query = (query or "").strip()
    if not query:
        return None
    pairs = tokenize(query)
    if not pairs:
        return None

    clauses = []
    # Bare words are OR-ed together (Gmail-style), then AND-ed with the
    # field clauses.  A lone bare word becomes a single TEXT clause.
    bare = [value for field, value in pairs if not field]
    if bare:
        if len(bare) == 1:
            clauses.append("TEXT %s" % _quote(bare[0]))
        else:
            inner = " OR ".join("TEXT %s" % _quote(w) for w in bare)
            clauses.append("(%s)" % inner)
    for field, value in pairs:
        if field:
            clauses.append("%s %s" % (field, _quote(value)))

    if len(clauses) == 1:
        return clauses[0]
    return " ".join(clauses)