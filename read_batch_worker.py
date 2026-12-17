"""Batch reading of the old email backlog (see cortex/read_batch.py). Cron: every 15 minutes."""
from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_FILE = DATA_DIR / "read-batch.log"
LOCK_FILE = DATA_DIR / "read-batch.lock"


def main() -> int:
    DATA_DIR.mkdir(exist_ok=True)
    logging.basicConfig(filename=LOG_FILE, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    with LOCK_FILE.open("a") as lock:
        os.chmod(lock.name, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        from app import application
        from cortex.ai import ai_automation_enabled
        from cortex.extensions import db
        from cortex.models import MailboxAccount
        from cortex.read_batch import daily_cap_usd, run_owner
        with application.app_context():
            if not ai_automation_enabled() or not daily_cap_usd():
                return 0
            owners = {a.user_id for a in MailboxAccount.query.filter_by(is_active=True).all()}
            for owner_id in owners:
                try:
                    created = run_owner(owner_id)
                    if created:
                        logging.info("Batch reading created %s items for owner id=%s.", created, owner_id)
                except Exception:
                    db.session.rollback()
                    logging.exception("Batch reading failed for owner id=%s.", owner_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
