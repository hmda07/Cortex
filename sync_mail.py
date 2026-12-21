"""Read-only IMAP synchronisation and optional follow-up extraction."""
from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path

from app import application
from cortex.ai import ai_automation_enabled, extract_follow_ups_for_mailbox
from cortex.briefings import BRIEFING_WINDOWS, create_briefing
from cortex.mail_sync import sync_account
from cortex.models import AuditEvent, MailboxAccount, User
from cortex.notifications import send_briefing_email
from cortex.extensions import db

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_FILE = DATA_DIR / "sync-mail.log"
LOCK_FILE = DATA_DIR / "sync-mail.lock"


def main() -> int:
    DATA_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        filename=LOG_FILE,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    kind = os.environ.get("CORTEX_BRIEFING_KIND", "").strip()
    briefing_mode = kind in BRIEFING_WINDOWS
    if kind and not briefing_mode:
        raise ValueError("Invalid briefing kind.")
    if briefing_mode:
        logging.info("Scheduled briefing %s started; waiting for sync lock.", kind)
        print(f"Scheduled briefing {kind} started; waiting for sync lock.", flush=True)
    with LOCK_FILE.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if briefing_mode else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.info("Sync skipped: another run is already active.")
            return 0

        with application.app_context():
            accounts = MailboxAccount.query.filter_by(is_active=True).all()
            automation_enabled = ai_automation_enabled()
            logging.info(
                "Starting sync for %s active mailbox account(s); follow-up extraction=%s.",
                len(accounts),
                "enabled" if automation_enabled else "disabled",
            )
            backfill_mode = os.environ.get("CORTEX_SEMANTIC_BACKFILL", "").strip() == "1"
            failures = 0
            follow_ups_created = 0
            logging.info("Semantic backfill mode=%s.", backfill_mode)
            owners={account.user_id for account in accounts}
            for account in accounts:
                try:
                    if not backfill_mode:
                        sync_account(account)
                except Exception:
                    failures += 1
                    logging.exception("Mailbox processing failed for account id=%s.", account.id)
            from cortex.read_pipeline import enqueue_owner,process_owner_reads
            for owner_id in owners:
                enqueue_owner(owner_id)
                if not briefing_mode:
                    # Owner rules first: "for information" mail is marked as read as soon as it arrives
                    # (no AI needed); Cortex still reads it for memory below.
                    try:
                        from cortex.info_read import run as run_info_read
                        marked=run_info_read(owner_id)
                        if marked['checked']:logging.info('Info-read rules for owner id=%s: %s',owner_id,marked)
                    except Exception:
                        db.session.rollback();logging.exception('Info-read rules failed for owner id=%s',owner_id)
                if automation_enabled and not briefing_mode:
                    try:follow_ups_created+=process_owner_reads(owner_id)
                    except Exception:
                        db.session.rollback();failures+=1;logging.exception('Cortex reading failed for owner id=%s',owner_id)
            kind = os.environ.get("CORTEX_BRIEFING_KIND", "").strip()
            if briefing_mode:
                for user in User.query.all():
                    if MailboxAccount.query.filter_by(user_id=user.id, is_active=True).first():
                        memory = create_briefing(user.id, kind)
                        send_briefing_email(user, memory)
                        db_event = AuditEvent(user_id=user.id, event_type=f"scheduled_briefing_{kind}")
                        db.session.add(db_event)
                        db.session.commit()
                logging.info("Scheduled briefing %s completed.", kind)
                print(f"Scheduled briefing {kind} completed.", flush=True)
            logging.info(
                "Sync completed with %s failure(s) and %s new follow-up(s).",
                failures,
                follow_ups_created,
            )
            return 1 if failures else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        logging.exception("Scheduled task failed.")
        raise
