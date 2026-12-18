#!/usr/bin/env python3
"""Local cache for the newest page of a folder listing.

The inbox window shows this cache immediately when it opens, so the most
recent messages are visible without waiting for IMAP; a background fetch
then refreshes the view and updates the cache. Only the newest page
(page 0, newest-first) is cached, keyed by account address and folder.
"""

import os
import time

from .config import CONFIG_DIR, load_json, save_json

CACHE_PATH = os.path.join(CONFIG_DIR, "inbox_cache.json")


def save_listing(address, folder, total, rows):
    """Store the newest page of headers for a folder: rows are
    (date, sender, subject[, unread]), newest first, as the inbox
    displays them.  Older 3-tuple caches remain loadable."""
    save_json(CACHE_PATH, {
        "address": (address or "").strip().lower(),
        "folder": (folder or "INBOX"),
        "total": total,
        "rows": [list(row) for row in rows],
        "saved": time.time(),
    })


def load_listing(address, folder):
    """Return (total, rows) for this account and folder, or None if nothing
    usable is cached (no cache, different account/folder, or malformed file)."""
    data = load_json(CACHE_PATH, {})
    if data.get("address") != (address or "").strip().lower():
        return None
    if data.get("folder", "INBOX") != (folder or "INBOX"):
        return None
    total = data.get("total")
    rows = data.get("rows")
    if not isinstance(total, int) or not isinstance(rows, list):
        return None
    # Guard against ragged rows from an older/hand-edited cache.  Rows are
    # 3-tuples in old caches and 4-tuples (with the unread flag) now.
    rows = [tuple(row) for row in rows
            if isinstance(row, list) and len(row) in (3, 4)]
    return total, rows