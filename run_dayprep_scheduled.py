"""06:45 Angola preparation; bounded retries, no automatic replay of uncertain email."""
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import fcntl
import logging

ZONE = ZoneInfo("Africa/Luanda")


def due_window(now):
    local = now.astimezone(ZONE)
    return local.hour == 6 and local.minute >= 45 or local.hour == 7 and local.minute <= 15


def execute_for_users(now):
    from app import application
    from cortex.extensions import db
    from cortex.models import AuditEvent, MailboxAccount, Memory, User
    from cortex.day_models import DayBriefingRun
    from cortex.briefings import create_briefing
    from cortex.notifications import send_briefing_email
    from cortex.mail_sync import sync_account
    local = now.astimezone(ZONE)
    window_start = datetime.combine(local.date(), time(6,45), ZONE).astimezone(timezone.utc)
    failures = 0
    with application.app_context():
        for user in User.query.all():
            accounts = MailboxAccount.query.filter_by(user_id=user.id,is_active=True).all()
            if not accounts:
                continue
            attempts = DayBriefingRun.query.filter_by(user_id=user.id,kind="daily").filter(DayBriefingRun.started_at >= window_start).order_by(DayBriefingRun.id.desc()).all()
            if any(r.status in {"sent","sending","delivery_failed","generating"} for r in attempts):
                logging.info("Scheduled preparation not replayed for owner id=%s: sent, active or uncertain delivery.",user.id)
                continue
            if len(attempts) >= 3 or any(r.error_code in {"credit_balance_exhausted","insufficient_quota","organization_spend_limit_exceeded","project_spend_limit_exceeded","organization_usage_limit_exceeded","api_key_missing"} for r in attempts):
                logging.info("Scheduled preparation requires owner action for owner id=%s.",user.id)
                continue
            try:
                for account in accounts:
                    try:
                        sync_account(account)
                    except Exception as exc:
                        logging.error("Mailbox source unavailable for owner id=%s, account id=%s, type=%s.",user.id,account.id,type(exc).__name__)
                from cortex.business_watches import process_watches
                try:process_watches(user.id,max_messages=300,max_seconds=45)
                except Exception:
                    db.session.rollback();logging.error('Business analysis unavailable for owner id=%s; sources retained.',user.id)
                reusable = next((r for r in attempts if r.status=="generated" and r.memory_id),None)
                memory = Memory.query.filter_by(user_id=user.id,id=reusable.memory_id).first() if reusable else create_briefing(user.id,"daily")
                if memory is None:
                    raise RuntimeError("saved_preparation_unavailable")
                run=DayBriefingRun.query.filter_by(user_id=user.id,memory_id=memory.id).order_by(DayBriefingRun.id.desc()).first()
                run.status="sending"
                db.session.commit()
                send_briefing_email(user,memory)
                db.session.add(AuditEvent(user_id=user.id,event_type="scheduled_briefing_daily"))
                db.session.commit()
                logging.info("Scheduled preparation sent for owner id=%s, memory id=%s.",user.id,memory.id)
            except Exception as exc:
                db.session.rollback()
                failures += 1
                logging.error("Scheduled preparation failed for owner id=%s, type=%s, code=%s.",user.id,type(exc).__name__,str(exc)[:160].replace("\n"," "))
    return 1 if failures else 0


def main(now=None):
    now=now or datetime.now(timezone.utc)
    if not due_window(now):
        return 0
    data=Path(__file__).resolve().parent/"data"
    data.mkdir(exist_ok=True)
    logging.basicConfig(filename=data/"briefing.log",level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    with (data/"sync-mail.lock").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.info("Preparation deferred: sync occupied. Next cron tick will retry within the Angola window.")
            return 0
        return execute_for_users(now)


if __name__=="__main__":
    raise SystemExit(main())