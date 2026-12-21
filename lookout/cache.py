#!/usr/bin/env python3
"""Local cache for the newest page of a folder listing.

The inbox window shows this cache immediately when it opens, so the most
recent messages are visible without waiting for IMAP; a background fetch
then refreshes the view and updates the cache.  Only the newest page
(page 0, newest-first) is cached.

Entries are keyed per account address and folder, so several accounts can
keep their listings side by side (the startup prefetch warms the active
account's INBOX while the main window is idle).  On-disk format:

    {"entries": {"address|FOLDER": {"total": n, "rows": [...], "saved": ts}}

The older single-slot format (``address``/``folder``/``total``/``rows``/
``saved`` at the top level) is still readable, and is migrated to the
new format the first time a listing is saved.
"""

import os
import time

from .config import CONFIG_DIR, load_json, save_json

CACHE_PATH = os.path.join(CONFIG_DIR, "inbox_cache.json")


def _key(address, folder):
    return "%s|%s" % ((address or "").strip().lower(), folder or "INBOX")


def _read_entries():
    """Return the on-disk cache as {key: entry-dict}, migrating the legacy
    single-slot format in memory (it is rewritten on the next save)."""
    data = load_json(CACHE_PATH, {})
    entries = data.get("entries")
    if isinstance(entries, dict):
        return entries
    # Legacy format: one listing at the top level, keyed by its own
    # address/folder so it only ever matches the account it was saved for.
    if isinstance(data.get("rows"), list) and isinstance(data.get("total"), int):
        return {_key(data.get("address"), data.get("folder")): data}
    return {}


def save_listing(address, folder, total, rows):
    """Store the newest page of headers for one account+folder: rows are
    (date, sender, subject[, unread[, uid]]), newest first, as the inbox
    displays them.  Older 3-/4-tuple caches remain loadable."""
    entries = _read_entries()
    entries[_key(address, folder)] = {
        "total": total,
        "rows": [list(row) for row in rows],
        "saved": time.time(),
    }
    save_json(CACHE_PATH, {"entries": entries})


def load_listing(address, folder):
    """Return (total, rows, saved) for this account and folder, or None if
    nothing usable is cached (no cache, different account/folder, or
    malformed entry).  ``saved`` is the time.time() stamp of the cached
    listing, or 0.0 when unknown."""
    entry = _read_entries().get(_key(address, folder))
    if not isinstance(entry, dict):
        return None
    total = entry.get("total")
    rows = entry.get("rows")
    if not isinstance(total, int) or not isinstance(rows, list):
        return None
    # Guard against ragged rows from an older/hand-edited cache.  Rows are
    # 3-tuples in old caches, 4-tuples with the unread flag, and 5-tuples
    # now (with the message's IMAP UID).
    rows = [tuple(row) for row in rows
            if isinstance(row, list) and len(row) in (3, 4, 5)]
    saved = entry.get("saved")
    if not isinstance(saved, (int, float)):
        saved = 0.0
    return total, rows, saved