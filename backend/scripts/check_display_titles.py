#!/usr/bin/env python3
"""Print listing titles that display_listing_title changes.

Read-only: SELECT title FROM properties. Does not write to the database.
"""

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_ROOT = os.path.dirname(SCRIPT_DIR)
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from sqlalchemy import text

from app.db.models import SessionLocal
from app.services.agent_logic import display_listing_title


def main() -> int:
    db = SessionLocal()
    try:
        rows = db.execute(text("SELECT title FROM properties WHERE title IS NOT NULL")).fetchall()
    finally:
        db.close()
    for (title,) in rows:
        before = str(title or "")
        after = display_listing_title(before)
        if after != before.strip():
            print(f"BEFORE: {before}")
            print(f"AFTER: {after}")
            print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
