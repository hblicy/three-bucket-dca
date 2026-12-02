from __future__ import annotations

import sys
import os
import logging
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from dca_tracker import fear_greed, vix
from dca_tracker.db import backup_db, init_db, write_lock
from dca_tracker.migration import migrate_all
from dca_tracker.notify import send_due_reminders, send_wework_text
from dca_tracker.cache import refresh_all


def _migrate_legacy() -> dict:
    with write_lock():
        backup = backup_db()
        if backup:
            print(f"backup: {backup}")
        return migrate_all()


def main() -> int:
    init_db()
    jobs = [
        ("reminders", send_due_reminders),
        ("fear_greed", lambda: fear_greed.poll(send_wework_text)),
        ("vix", lambda: vix.poll(send_wework_text)),
        ("cache", refresh_all),
    ]
    if os.environ.get("DCA_UPDATE_MIGRATE_LEGACY", "").lower() in {"1", "true", "yes"}:
        jobs.insert(0, ("migration", _migrate_legacy))
    failed = False
    for name, job in jobs:
        try:
            print(f"{name}:", job(), flush=True)
        except Exception:
            logging.getLogger(__name__).exception("Scheduled job failed: %s", name)
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
