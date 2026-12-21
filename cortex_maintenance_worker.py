"""Background upkeep that needs no user action. Cron: every 15 minutes.

1. Gives attachments that older versions gave up on another pass (zip, plist, AI routing).
2. Transcribes images, scanned PDFs and old Office files with the AI (own daily cap).
3. Organises emails and memories by person and company, and writes their profiles.
4. Marks as read every unread inbox email, of any age, that fits the owner's read rules
   (the sync only looks at the last 30 days, to stay fast).
"""
from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_FILE = DATA_DIR / "maintenance.log"
LOCK_FILE = DATA_DIR / "maintenance.lock"


def _step(name, function, *args, **kwargs):
    from cortex.extensions import db
    try:
        result = function(*args, **kwargs)
        if result:
            logging.info("%s: %s", name, result)
    except Exception:
        db.session.rollback()
        logging.exception("%s failed.", name)


def _sweep_rules(owner_id):
    from cortex import info_read
    result = info_read.run(owner_id, max_messages=200, max_seconds=120, days=None)
    return result if result["checked"] else None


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
        from cortex.models import MailboxAccount
        from cortex import attachment_ai, people
        with application.app_context():
            owners = sorted({a.user_id for a in MailboxAccount.query.filter_by(is_active=True).all()})
            for owner_id in owners:
                _step(f"owner {owner_id} attachments reclassified", attachment_ai.reclassify_existing, owner_id, limit=400, max_seconds=90)
                _step(f"owner {owner_id} messages indexed", people.index_messages, owner_id, limit=4000, max_seconds=90)
                _step(f"owner {owner_id} memories linked", people.index_memories, owner_id, limit=3000)
                _step(f"owner {owner_id} old unread marked by rules", _sweep_rules, owner_id)
                if ai_automation_enabled():
                    _step(f"owner {owner_id} attachments transcribed", attachment_ai.transcribe_pending, owner_id, max_seconds=300)
                    _step(f"owner {owner_id} profiles written", people.refresh_profiles, owner_id, max_seconds=150)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
