"""Entry point for cPanel scheduled briefings. It never handles credentials itself."""

import argparse
import logging
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo

from app import create_app
from cortex.briefings import create_briefing
from cortex.extensions import db
from cortex.mail_sync import sync_account
from cortex.models import MailboxAccount, Memory, User
from cortex.notifications import send_briefing_email


LOG_PATH = "/home/fragonc2/cortex/briefing-run.log"


def status(message):
    """Persist a minimal execution trace that never includes credentials."""
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(f"{message}\n")


def scheduled_day_if_due(enabled):
    """Return the Angola date only during the 06:30 retry window."""
    if not enabled:
        return None
    now = datetime.now(ZoneInfo("Africa/Luanda"))
    if now.hour != 6 or now.minute < 30:
        return False
    return now.date().isoformat()


def main():
    logging.basicConfig(filename=LOG_PATH, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", help="Optional Cortex user email")
    parser.add_argument("--kind", default="daily")
    parser.add_argument("--schedule-daily", action="store_true", help="Run once after 06:30 Africa/Luanda")
    args = parser.parse_args()

    schedule_day = scheduled_day_if_due(args.schedule_daily)
    if schedule_day is False:
        return
    marker = f"briefing_date:{schedule_day}" if schedule_day else None
    attempt_marker = f"briefing_attempt:{schedule_day}" if schedule_day else None

    app = create_app()
    with app.app_context():
        users = User.query.filter_by(email=args.user.strip().lower()).all() if args.user else User.query.all()
        if not users:
            raise SystemExit("No Cortex users found")
        status(f"users={len(users)} schedule_day={schedule_day or 'manual'}")
        for user in users:
            if marker and Memory.query.filter_by(user_id=user.id).filter(Memory.tags.contains(marker)).first():
                status(f"skip user={user.id} already_sent={schedule_day}")
                continue

            existing = (Memory.query.filter_by(user_id=user.id).filter(Memory.tags.contains(attempt_marker)).first()
                        if attempt_marker else None)
            if existing:
                memory = existing
                status(f"retry user={user.id} memory={memory.id}")
            else:
                accounts = MailboxAccount.query.filter_by(user_id=user.id, is_active=True).all()
                status(f"user={user.id} active_accounts={len(accounts)}")
                if not accounts:
                    continue
                for account in accounts:
                    status(f"sync account={account.id}")
                    sync_account(account)
                memory = create_briefing(user.id, args.kind)
                if attempt_marker:
                    memory.tags = f"{memory.tags},{attempt_marker}"
                    db.session.commit()
                status(f"memory={memory.id}")

            send_briefing_email(user, memory)
            if marker:
                memory.tags = f"{memory.tags},{marker}"
                db.session.commit()
            print(f"Briefing saved: {memory.id}")
            logging.info("Briefing saved for user id %s, memory id %s", user.id, memory.id)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logging.exception("Briefing run failed")
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            traceback.print_exc(file=handle)
        raise
