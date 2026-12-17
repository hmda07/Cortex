"""Nightly HTML cleanup of emails already read into memory (see cortex/html_cleanup.py). Cron: once a night."""
from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_FILE = DATA_DIR / "html-cleanup.log"
LOCK_FILE = DATA_DIR / "html-cleanup.lock"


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
        from cortex.extensions import db
        from cortex.html_cleanup import KIND, run
        from cortex.receipt_rules import CortexRule
        with application.app_context():
            for owner_id in {r.user_id for r in CortexRule.query.filter_by(kind=KIND, enabled=True).all()}:
                try:
                    result = run(owner_id)
                    logging.info("HTML cleanup for owner id=%s: %s", owner_id, result)
                except Exception:
                    db.session.rollback()
                    logging.exception("HTML cleanup failed for owner id=%s.", owner_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
